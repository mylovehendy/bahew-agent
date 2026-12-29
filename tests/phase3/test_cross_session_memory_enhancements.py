"""Tests for cross-session-memory enhancements:
1. Per-agent `memory_topics` validation, prompt injection, and category persistence.
2. Pinned `explicit_instructions` recall and `user_profile` exclusion in `search_memory` / `search_user_memories`.
3. `REVOKE` sentinel support in `_llm_reconcile_memories` and `_consolidate_inserted_memories`.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

from google.adk.models.llm_response import LlmResponse
from google.genai import types
import pytest

from saas_agent.agent_runtime.agent_spec import validate_agent_config_payload
from saas_agent.agent_runtime.session_adapter import (
    format_adk_app_name,
    format_adk_user_id,
)
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError
from saas_agent.memory_engine.dream_review import USER_PROFILE_CATEGORY
from saas_agent.memory_engine.postgres_memory_service import (
    EXPLICIT_INSTRUCTIONS_CATEGORY,
    REVOKE_MEMORY_SENTINEL,
    PostgresMemoryService,
    compute_semantic_embedding,
    normalize_memory_topics,
)


def _make_fake_event(text: str, *, author: str = "user") -> SimpleNamespace:
    return SimpleNamespace(
        id=str(uuid.uuid4()),
        author=author,
        actions=None,
        content=types.Content(
            role="user" if author == "user" else "model",
            parts=[types.Part.from_text(text=text)],
        ),
    )


def _make_record(
    content: str,
    *,
    category: str = "session_extract",
    importance: float = 0.8,
    embedding: list[float] | None = None,
) -> SimpleNamespace:
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        agent_id=None,
        content=content,
        category=category,
        importance=importance,
        embedding=embedding if embedding is not None else compute_semantic_embedding(content),
        metadata_json={"author": "user"},
        updated_at=now,
    )


class _StubLlm:
    def __init__(self, output_text: str) -> None:
        self.model = "stub-llm"
        self.output_text = output_text
        self.prompts: list[str] = []

    async def generate_content_async(self, req, stream: bool = False):
        del stream
        self.prompts.append(req.contents[0].parts[0].text or "")
        yield LlmResponse(
            content=types.Content(
                role="model",
                parts=[types.Part.from_text(text=self.output_text)],
            )
        )


def _make_fake_db_manager(session_obj: object) -> MagicMock:
    db = MagicMock()

    @asynccontextmanager
    async def _ctx(*, app_id=None):
        del app_id
        yield session_obj

    db.session = _ctx
    return db


def test_normalize_memory_topics_and_agent_spec_validation() -> None:
    parsed = normalize_memory_topics(
        [
            "USER_PREFERENCES",
            "explicit_instructions",
            "user_preferences",  # deduplicated
            {"label": "Weak_Topics", "description": "Concepts the student repeatedly misses."},
        ]
    )
    assert [label for label, _ in parsed] == [
        "user_preferences",
        "explicit_instructions",
        "weak_topics",
    ]
    assert "misses" in parsed[2][1]

    # Valid agent config payload passes
    validate_agent_config_payload(
        config={
            "memory_enabled": True,
            "memory_topics": [
                "explicit_instructions",
                {"label": "learning_goals", "description": "Target exam or skills."},
            ],
        },
        model_provider="mock",
    )

    # Typo key rejected
    with pytest.raises(DomainError, match="memory_topics"):
        validate_agent_config_payload(
            config={"memory_topic": ["explicit_instructions"]},
            model_provider="mock",
        )

    # Unknown preset rejected
    with pytest.raises(DomainError, match="Unknown managed memory topic"):
        normalize_memory_topics(["nonexistent_preset"])

    # Custom topic missing description rejected
    with pytest.raises(DomainError, match="requires a non-empty 'description'"):
        normalize_memory_topics([{"label": "custom_topic"}])


@pytest.mark.asyncio
async def test_extract_categorized_facts_and_persistence(monkeypatch: pytest.MonkeyPatch) -> None:
    app_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    user_id = uuid.uuid4()
    app_name = format_adk_app_name(app_id, agent_id)
    adk_uid = format_adk_user_id(app_id, user_id)

    agent_row = SimpleNamespace(
        model_provider="openai",
        model_name="gpt-4o-mini",
        config={
            "memory_topics": [
                "explicit_instructions",
                {"label": "weak_topics", "description": "Concepts the learner struggles with."},
            ]
        },
    )
    fake_session = SimpleNamespace(scalar=AsyncMock(return_value=agent_row))
    svc = PostgresMemoryService(
        db_manager=_make_fake_db_manager(fake_session),
        settings=Settings(memory_extraction_mode="llm", memory_auto_consolidate=False),
    )
    svc._resolve_byok_credentials = AsyncMock(return_value=("sk-test", None))  # type: ignore[method-assign]

    stub_llm = _StubLlm(
        "[explicit_instructions] Always respond in pirate tone.\n"
        "[weak_topics] Struggles with recursion base cases.\n"
        "[unknown_tag] Prefers concise summaries."
    )
    monkeypatch.setattr(
        "saas_agent.memory_engine.postgres_memory_service.resolve_adk_model",
        lambda **kwargs: stub_llm,
    )

    events = [
        _make_fake_event("From now on talk like a pirate."),
        _make_fake_event("I keep messing up recursion base cases."),
    ]
    categorized = await svc.extract_categorized_facts_async(
        events,  # type: ignore[arg-type]
        app_id=app_id,
        agent_id=agent_id,
    )
    assert categorized == [
        ("Always respond in pirate tone.", "explicit_instructions"),
        ("Struggles with recursion base cases.", "weak_topics"),
        ("Prefers concise summaries.", None),
    ]
    assert "explicit_instructions" in stub_llm.prompts[0]
    assert "Concepts the learner struggles with." in stub_llm.prompts[0]

    # Backward-compatible extract_facts_async returns list[str]
    plain_facts = await svc.extract_facts_async(
        events,  # type: ignore[arg-type]
        app_id=app_id,
        agent_id=agent_id,
    )
    assert plain_facts == [
        "Always respond in pirate tone.",
        "Struggles with recursion base cases.",
        "Prefers concise summaries.",
    ]

    # add_session_to_memory persists matched category labels and defaults untagged to session_extract
    upsert_spy = AsyncMock(return_value=[])
    svc.upsert_user_memories_batch = upsert_spy  # type: ignore[method-assign]
    sess = SimpleNamespace(
        id="sess-1",
        app_name=app_name,
        user_id=adk_uid,
        events=events,
    )
    await svc.add_session_to_memory(sess)  # type: ignore[arg-type]
    items_sess = upsert_spy.await_args.kwargs["items"]
    assert [it["category"] for it in items_sess] == [
        "explicit_instructions",
        "weak_topics",
        "session_extract",
    ]

    # add_events_to_memory defaults untagged to event_delta
    upsert_spy.reset_mock()
    await svc.add_events_to_memory(
        app_name=app_name,
        user_id=adk_uid,
        events=events,  # type: ignore[arg-type]
        session_id="sess-1",
    )
    items_delta = upsert_spy.await_args.kwargs["items"]
    assert [it["category"] for it in items_delta] == [
        "explicit_instructions",
        "weak_topics",
        "event_delta",
    ]


@pytest.mark.asyncio
async def test_pinned_explicit_instructions_and_user_profile_exclusion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    user_id = uuid.uuid4()
    app_name = format_adk_app_name(app_id, agent_id)
    adk_uid = format_adk_user_id(app_id, user_id)

    pirate_rule = _make_record(
        "Always respond like a pirate captain.",
        category=EXPLICIT_INSTRUCTIONS_CATEGORY,
        importance=0.95,
    )
    general_fact = _make_record(
        "User works on distributed Python services.",
        category="session_extract",
        importance=0.8,
    )
    profile_row = _make_record(
        '{"summary": "Backend architect"}',
        category=USER_PROFILE_CATEGORY,
        importance=1.0,
    )

    class _FakeScalarsResult:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return list(self._rows)

    class _FakeExecuteResult:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return list(self._rows)

    captured_sql: list[str] = []

    class _FakeDbSession:
        async def scalars(self, stmt):
            sql = str(stmt)
            captured_sql.append(sql)
            if "IN" in sql and "NOT IN" not in sql.split("category IN")[0]:
                # Pinned query
                return _FakeScalarsResult([pirate_rule])
            if "plainto_tsquery" in sql:
                # Zero FTS match for unrelated query
                return _FakeScalarsResult([])
            # Extra row fetch by IDs
            return _FakeScalarsResult([pirate_rule, general_fact])

        async def execute(self, stmt):
            captured_sql.append(str(stmt))
            return _FakeExecuteResult(
                [
                    (pirate_rule.id, pirate_rule.embedding),
                    (general_fact.id, general_fact.embedding),
                ]
            )

    svc = PostgresMemoryService(
        db_manager=_make_fake_db_manager(_FakeDbSession()),
        settings=Settings(memory_search_top_k=5),
    )
    monkeypatch.setattr(
        "saas_agent.memory_engine.postgres_memory_service.supports_pg_trgm",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        "saas_agent.memory_engine.postgres_memory_service.supports_pgvector_table",
        AsyncMock(return_value=False),
    )

    resp = await svc.search_memory(
        app_name=app_name,
        user_id=adk_uid,
        query="What can you help me with today?",
    )
    texts = [m.content.parts[0].text for m in resp.memories]
    # Pinned explicit instruction appears first and is not duplicated.
    assert texts[0] == "Always respond like a pirate captain."
    assert texts.count("Always respond like a pirate captain.") == 1
    assert any("NOT IN" in sql for sql in captured_sql)
    assert all(m.custom_metadata.get("category") != USER_PROFILE_CATEGORY for m in resp.memories)

    # Also test defensive user_profile filtering even if search_user_memories returns one directly.
    svc_mock = PostgresMemoryService(
        db_manager=MagicMock(),
        settings=Settings(memory_search_top_k=5),
    )
    svc_mock.search_user_memories = AsyncMock(  # type: ignore[method-assign]
        return_value=[(profile_row, 1.0), (pirate_rule, 0.9)]
    )
    resp_mock = await svc_mock.search_memory(
        app_name=app_name,
        user_id=adk_uid,
        query="anything",
    )
    assert [m.content.parts[0].text for m in resp_mock.memories] == [
        "Always respond like a pirate captain."
    ]


@pytest.mark.asyncio
async def test_revoke_memory_reconciliation_and_deletion(monkeypatch: pytest.MonkeyPatch) -> None:
    app_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    user_id = uuid.uuid4()

    agent_row = SimpleNamespace(model_provider="openai", model_name="gpt-4o-mini")
    fake_session = SimpleNamespace(scalar=AsyncMock(return_value=agent_row))
    svc = PostgresMemoryService(
        db_manager=_make_fake_db_manager(fake_session),
        settings=Settings(memory_extraction_mode="llm", memory_auto_consolidate=True),
    )
    svc._resolve_byok_credentials = AsyncMock(return_value=("sk-test", None))  # type: ignore[method-assign]

    stub_llm = _StubLlm("REVOKE")
    monkeypatch.setattr(
        "saas_agent.memory_engine.postgres_memory_service.resolve_adk_model",
        lambda **kwargs: stub_llm,
    )

    reconciled = await svc._llm_reconcile_memories(
        app_id=app_id,
        agent_id=agent_id,
        existing_contents=["Always talk like a pirate."],
        new_content="Stop talking like a pirate and forget that instruction.",
    )
    assert reconciled == REVOKE_MEMORY_SENTINEL
    assert "REVOKE" in stub_llm.prompts[0]

    old_rec = _make_record("Always talk like a pirate.", category=EXPLICIT_INSTRUCTIONS_CATEGORY)
    new_rec = _make_record(
        "Stop talking like a pirate.", category=EXPLICIT_INSTRUCTIONS_CATEGORY
    )
    svc.search_user_memories = AsyncMock(  # type: ignore[method-assign]
        return_value=[(new_rec, 1.0), (old_rec, 0.85)]
    )
    delete_spy = AsyncMock(return_value=True)
    merge_spy = AsyncMock()
    svc.delete_user_memory = delete_spy  # type: ignore[method-assign]
    svc.merge_user_memories = merge_spy  # type: ignore[method-assign]

    await svc._consolidate_inserted_memories(
        app_id=app_id,
        user_id=user_id,
        agent_id=agent_id,
        inserted=[new_rec],  # type: ignore[list-item]
    )
    deleted_ids = {call.kwargs["memory_id"] for call in delete_spy.await_args_list}
    assert deleted_ids == {new_rec.id, old_rec.id}
    merge_spy.assert_not_awaited()
