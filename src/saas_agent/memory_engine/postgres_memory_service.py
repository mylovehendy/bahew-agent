"""PostgreSQL-backed Long-Term Memory Engine implementing ADK `BaseMemoryService`.

Requirement #3:
- Designed as an independent Memory Engine implementing ADK's `BaseMemoryService`.
- Supports semantic retrieval (vector cosine similarity + pgvector compatibility),
  memory extraction from sessions/events, memory updates, SHA-256 deduplication,
  deletion, and app/user-scoped management APIs.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from contextlib import suppress
import hashlib
import json
import logging
import math
import re
from typing import Any, Optional
import unicodedata
import uuid

from google.adk.events import get_active_events
from google.adk.events.event import Event as ADKEvent
from google.adk.memory.base_memory_service import (
    BaseMemoryService,
    SearchMemoryResponse,
)
from google.adk.memory.in_memory_memory_service import InMemoryMemoryService
from google.adk.memory.memory_entry import MemoryEntry
from google.adk.models.llm_request import LlmRequest
from google.adk.sessions.session import Session as ADKSession
from google.genai import types
from sqlalchemy import delete, desc, func, select, text

from saas_agent.agent_runtime.model_router import resolve_adk_model, resolve_app_default_model
from saas_agent.api_gateway.routers.usage import TOKENS_COUNTER
from saas_agent.config import Settings, get_settings
from saas_agent.domain.crypto import CredentialVault
from saas_agent.domain.exceptions import (
    DomainError,
    PermissionDeniedError,
    ResourceNotFoundError,
)
from saas_agent.domain.models import (
    AgentAppBindingModel,
    AgentModel,
    MemoryRecordModel,
    AppCredentialModel,
    utcnow,
)
from saas_agent.infra.database import DatabaseManager
from saas_agent.memory_engine.content_safety import scan_memory_content
from saas_agent.memory_engine.dream_review import (
    USER_PROFILE_CATEGORY,
    UserProfileData,
    build_dream_review_prompt,
    coerce_user_profile,
    parse_dream_review_json,
)

logger = logging.getLogger(__name__)

_EMBED_DIM = 64
DEFAULT_MEMORY_PRELOAD_MAX_CHARS = 4_000
_PRELOAD_TRUNCATED_SUFFIX = " […truncated]"
_PRELOAD_MIN_FRAGMENT_CHARS = 64
EXPLICIT_INSTRUCTIONS_CATEGORY = "explicit_instructions"
DEFAULT_PINNED_INSTRUCTIONS_LIMIT = 3
REVOKE_MEMORY_SENTINEL = "REVOKE"

MANAGED_MEMORY_TOPICS: dict[str, str] = {
    "user_personal_info": (
        "Personal facts about the user (names, relationships, location, occupation, hobbies, important dates)."
    ),
    "user_preferences": (
        "User likes, dislikes, preferred tools, formatting, tone, and workflow preferences."
    ),
    "key_conversation_details": (
        "Important project milestones, decisions, outcomes, and ongoing commitments."
    ),
    "explicit_instructions": (
        "Standing instructions the user explicitly asks the assistant to always follow, remember, or stop/forget."
    ),
}
_MEMORY_TOPIC_LABEL_RE = re.compile(r"^[a-z0-9][a-z0-9_:-]{0,63}$")
_TAGGED_FACT_RE = re.compile(r"^\[([a-zA-Z0-9_:-]+)\]\s*(.+)$")


def normalize_memory_topics(raw_topics: Any) -> list[tuple[str, str]]:
    """Validate and normalize per-agent `memory_topics` into `(label, description)` pairs."""
    if raw_topics is None:
        return []
    if isinstance(raw_topics, (str, bytes)) or not isinstance(raw_topics, (list, tuple)):
        raise DomainError("Agent config 'memory_topics' must be a list")

    normalized: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in raw_topics:
        if isinstance(item, str):
            label = item.strip().lower()
            if label not in MANAGED_MEMORY_TOPICS:
                raise DomainError(
                    f"Unknown managed memory topic '{item}'; use one of {sorted(MANAGED_MEMORY_TOPICS)} "
                    "or pass {'label': ..., 'description': ...}"
                )
            desc_text = MANAGED_MEMORY_TOPICS[label]
        elif isinstance(item, Mapping):
            label = str(item.get("label") or item.get("name") or "").strip().lower()
            if not label or not _MEMORY_TOPIC_LABEL_RE.match(label):
                raise DomainError(
                    f"Invalid memory topic label '{label}'; must match {_MEMORY_TOPIC_LABEL_RE.pattern}"
                )
            desc_text = str(item.get("description") or "").strip()
            if not desc_text and label in MANAGED_MEMORY_TOPICS:
                desc_text = MANAGED_MEMORY_TOPICS[label]
            if not desc_text:
                raise DomainError(
                    f"Custom memory topic '{label}' requires a non-empty 'description'"
                )
        else:
            raise DomainError(
                "Each memory_topics entry must be a preset name or {label, description} object"
            )
        if label not in seen:
            seen.add(label)
            normalized.append((label, desc_text))
    return normalized


def compute_content_hash(content: str) -> str:
    """Compute canonical SHA-256 hash of NFC-normalized memory content for deduplication."""
    normalized = " ".join(unicodedata.normalize("NFC", content).strip().lower().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def tokenize_hybrid_terms(text_val: str) -> set[str]:
    """Tokenize NFC-normalized text into Unicode words plus CJK/Japanese bigrams (unigram fallback)."""
    cleaned = unicodedata.normalize("NFC", text_val).lower().strip()
    if not cleaned:
        return set()
    tokens: set[str] = set()
    for seg in re.findall(r"[\u4e00-\u9fff\u3040-\u30ff]+|[^\W]+", cleaned):
        first_cp = ord(seg[0])
        is_cjk_kana = (0x4E00 <= first_cp <= 0x9FFF) or (0x3040 <= first_cp <= 0x30FF)
        if is_cjk_kana:
            if len(seg) == 1:
                tokens.add(seg)
            else:
                for i in range(len(seg) - 1):
                    tokens.add(seg[i : i + 2])
        elif seg.strip("_"):
            tokens.add(seg)
    return tokens


def compute_semantic_embedding(text: str, dim: int = _EMBED_DIM) -> list[float]:
    """Compute a deterministic L2-normalized semantic feature embedding vector.

    Uses character n-gram + word token feature hashing into a dense float vector
    so semantic similarity search works deterministically in PostgreSQL (and pgvector)
    without requiring external embedding API calls, while also allowing pluggable
    external embeddings when configured.
    """
    vec = [0.0] * dim
    cleaned = unicodedata.normalize("NFC", text).lower().strip()
    if not cleaned:
        return vec

    tokens = [
        t
        for t in re.findall(r"[\u4e00-\u9fff\u3040-\u30ff]|[^\W]+", cleaned)
        if t.strip("_")
    ]
    # Include unigrams, bigrams, and character trigrams for semantic & multilingual recall
    features: list[tuple[str, float]] = [(t, 1.5) for t in tokens]
    for i in range(len(tokens) - 1):
        features.append((f"{tokens[i]}_{tokens[i + 1]}", 2.0))
    for i in range(max(0, len(cleaned) - 2)):
        features.append((cleaned[i : i + 3], 0.5))

    for feat, weight in features:
        digest = hashlib.md5(feat.encode("utf-8")).digest()
        idx = int.from_bytes(digest[:4], "little") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign * weight

    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0:
        vec = [round(v / norm, 6) for v in vec]
    return vec


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute cosine similarity between two normalized embedding vectors."""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    return sum(a * b for a, b in zip(vec_a, vec_b))


def format_pgvector_literal(vec: Sequence[float]) -> str:
    """Format a float vector into PostgreSQL pgvector text literal `[x,y,...]`."""
    cleaned: list[str] = []
    for val in vec:
        num = float(val)
        if not math.isfinite(num):
            num = 0.0
        cleaned.append(f"{num:.8g}")
    return "[" + ",".join(cleaned) + "]"


HNSW_INDEXED_VECTOR_DIMS: frozenset[int] = frozenset({64, 768, 1024, 1536})
HNSW_INDEXED_HALFVEC_DIMS: frozenset[int] = frozenset({3072})
_PG_CAPABILITY_CACHE: dict[tuple[str, str], bool] = {}


def clear_pg_capability_cache() -> None:
    """Clear cached PostgreSQL extension/column capability probes."""
    _PG_CAPABILITY_CACHE.clear()


def _db_cache_key(db_session: Any) -> str:
    bind = getattr(db_session, "bind", None)
    if bind is None and hasattr(db_session, "get_bind"):
        try:
            bind = db_session.get_bind()
        except Exception:
            bind = None
    url = getattr(bind, "url", None) if bind is not None else None
    return str(url) if url is not None else "default"


async def supports_pg_trgm(db_session: Any) -> bool:
    """Return True if PostgreSQL `pg_trgm` extension is installed for CJK/fuzzy GIN recall."""
    cache_key = (_db_cache_key(db_session), "pg_trgm")
    if cache_key in _PG_CAPABILITY_CACHE:
        return _PG_CAPABILITY_CACHE[cache_key]
    try:
        has_ext = (
            await db_session.execute(
                text("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'")
            )
        ).scalar()
        result = bool(has_ext)
        _PG_CAPABILITY_CACHE[cache_key] = result
        return result
    except Exception:
        return False


async def supports_pgvector_table(db_session: Any, table_name: str) -> bool:
    """Return True if PostgreSQL `vector` extension and `{table_name}.embedding_vec` exist."""
    cache_key = (_db_cache_key(db_session), f"pgvector:{table_name}")
    if cache_key in _PG_CAPABILITY_CACHE:
        return _PG_CAPABILITY_CACHE[cache_key]
    try:
        has_ext = (
            await db_session.execute(
                text("SELECT 1 FROM pg_extension WHERE extname = 'vector'")
            )
        ).scalar()
        if not has_ext:
            _PG_CAPABILITY_CACHE[cache_key] = False
            return False
        has_col = (
            await db_session.execute(
                text(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_name = :tname AND column_name = 'embedding_vec'"
                ),
                {"tname": table_name},
            )
        ).scalar()
        result = bool(has_col)
        _PG_CAPABILITY_CACHE[cache_key] = result
        return result
    except Exception:
        return False


async def supports_pgvector_halfvec(db_session: Any) -> bool:
    """Return True if PostgreSQL pgvector `halfvec` type is available."""
    cache_key = (_db_cache_key(db_session), "pgvector_halfvec")
    if cache_key in _PG_CAPABILITY_CACHE:
        return _PG_CAPABILITY_CACHE[cache_key]
    try:
        has_type = (
            await db_session.execute(
                text("SELECT 1 FROM pg_type WHERE typname = 'halfvec'")
            )
        ).scalar()
        result = bool(has_type)
        _PG_CAPABILITY_CACHE[cache_key] = result
        return result
    except Exception:
        return False


async def sync_pgvector_embeddings(
    db_session: Any,
    *,
    table_name: str,
    rows: Sequence[tuple[uuid.UUID, Sequence[float]]],
) -> None:
    """Populate `{table_name}.embedding_vec` in batches via PostgreSQL `unnest` when available."""
    if not rows or table_name not in ("memories", "knowledge_chunks"):
        return
    if not await supports_pgvector_table(db_session, table_name):
        return
    valid_rows = [(row_id, emb) for row_id, emb in rows if emb]
    if not valid_rows:
        return
    batch_size = 500
    for start in range(0, len(valid_rows), batch_size):
        batch = valid_rows[start : start + batch_size]
        rids = [rid for rid, _emb in batch]
        vecs = [format_pgvector_literal(emb) for _rid, emb in batch]
        await db_session.execute(
            text(
                f"""
                UPDATE {table_name} AS t
                SET embedding_vec = CAST(v.vec AS vector)
                FROM (
                    SELECT unnest(CAST(:rids AS uuid[])) AS id,
                           unnest(CAST(:vecs AS text[])) AS vec
                ) AS v
                WHERE t.id = v.id
                """
            ),
            {"rids": rids, "vecs": vecs},
        )


def parse_adk_scope(app_name: str, user_id: str) -> tuple[uuid.UUID, uuid.UUID, Optional[uuid.UUID]]:
    """Extract `(app_id, user_id, agent_id)` from namespaced ADK `app_name` and `user_id`.

    Supports:
    - `app_name = "app_<app_hex>_a_<agent_hex>"` (ADK `App` valid identifier format)
    - `app_name = "t_<tenant_hex>_a_<agent_hex>"` / `"t:<tenant_uuid>:a:<agent_uuid>"` (legacy)
    """
    agent_id: Optional[uuid.UUID] = None
    app_from_name: Optional[uuid.UUID] = None
    if app_name.startswith("app_") and "_a_" in app_name:
        rest = app_name[4:]
        a_part, ag_part = rest.split("_a_", 1)
        app_from_name = uuid.UUID(a_part)
        agent_id = uuid.UUID(ag_part)
    elif app_name.startswith("t_") and "_a_" in app_name:
        rest = app_name[2:]
        t_part, a_part = rest.split("_a_", 1)
        app_from_name = uuid.UUID(t_part)
        agent_id = uuid.UUID(a_part)
    elif app_name.startswith("t:") and ":a:" in app_name:
        parts = app_name.split(":")
        app_from_name = uuid.UUID(parts[1])
        agent_id = uuid.UUID(parts[3])

    if user_id.startswith("app_") and "_u_" in user_id:
        rest = user_id[4:]
        a_part, u_part = rest.split("_u_", 1)
        app_from_user = uuid.UUID(a_part)
        parsed_user_id = uuid.UUID(u_part)
    elif user_id.startswith("t_") and "_u_" in user_id:
        rest = user_id[2:]
        t_part, u_part = rest.split("_u_", 1)
        app_from_user = uuid.UUID(t_part)
        parsed_user_id = uuid.UUID(u_part)
    elif user_id.startswith("t:") and ":u:" in user_id:
        parts = user_id.split(":")
        app_from_user = uuid.UUID(parts[1])
        parsed_user_id = uuid.UUID(parts[3])
    else:
        raise PermissionDeniedError(
            f"Invalid un-namespaced ADK user_id '{user_id}' passed to MemoryEngine"
        )

    if app_from_name is not None and app_from_name != app_from_user:
        raise PermissionDeniedError("Cross-app mismatch between app_name and user_id")

    return app_from_user, parsed_user_id, agent_id


def _filter_live_events(events: Sequence[ADKEvent]) -> list[ADKEvent]:
    """Exclude events rolled back by ADK session rewind markers."""
    if not events:
        return []
    if not any(
        getattr(getattr(e, "actions", None), "rewind_before_invocation_id", None)
        for e in events
    ):
        return list(events)
    return list(get_active_events(list(events)))


def extract_facts_from_events(events: Sequence[ADKEvent]) -> list[str]:
    """Extract meaningful user and assistant facts from ADK events for long-term memory."""
    facts: list[str] = []
    for event in _filter_live_events(events):
        if not event.content or not event.content.parts:
            continue
        for part in event.content.parts:
            # Never store internal hidden thoughts in user memory!
            if getattr(part, "thought", False):
                continue
            text_val = getattr(part, "text", None)
            if text_val and isinstance(text_val, str):
                cleaned = text_val.strip()
                if len(cleaned) >= 6:
                    facts.append(cleaned)
    return facts


def _extract_labeled_turns_from_events(events: Sequence[ADKEvent]) -> list[str]:
    """Format visible non-thought turns with speaker labels for LLM fact distillation."""
    turns: list[str] = []
    for event in _filter_live_events(events):
        if not event.content or not event.content.parts:
            continue
        author = str(getattr(event, "author", None) or getattr(event.content, "role", None) or "unknown")
        for part in event.content.parts:
            if getattr(part, "thought", False):
                continue
            text_val = getattr(part, "text", None)
            if text_val and isinstance(text_val, str):
                cleaned = text_val.strip()
                if len(cleaned) >= 6:
                    turns.append(f"[{author}] {cleaned}")
    return turns


class PostgresMemoryService(BaseMemoryService):
    """Independent PostgreSQL Memory Engine implementing ADK `BaseMemoryService`."""

    def __init__(
        self,
        db_manager: DatabaseManager,
        settings: Optional[Settings] = None,
        credential_vault: Optional[CredentialVault] = None,
        redis_manager: Optional[Any] = None,
        session_adapter: Optional[Any] = None,
        preload_max_chars: Optional[int] = None,
    ) -> None:
        self._db = db_manager
        self._settings = settings or get_settings()
        self._credential_vault = credential_vault
        self._redis = redis_manager
        self._session_adapter = session_adapter
        self._preload_max_chars = (
            int(preload_max_chars)
            if preload_max_chars is not None and int(preload_max_chars) > 0
            else None
        )
        self._ingest_queue: Optional[asyncio.Queue[ADKSession]] = None
        self._worker_task: Optional[asyncio.Task[None]] = None
        self._inflight_ingestions: int = 0
        self._gemini_clients: dict[tuple[str, str], Any] = {}

    def _get_gemini_client(
        self,
        api_key: str,
        api_base: Optional[str] = None,
    ) -> Any:
        clean_base = (api_base or "").strip().rstrip("/")
        cache_key = (api_key, clean_base)
        client = self._gemini_clients.get(cache_key)
        if client is None:
            from google import genai

            client_kwargs: dict[str, Any] = {"api_key": api_key}
            if clean_base:
                client_kwargs["http_options"] = {"base_url": clean_base}
            client = genai.Client(**client_kwargs)
            if len(self._gemini_clients) >= 32:
                self._gemini_clients.clear()
            self._gemini_clients[cache_key] = client
        return client

    def start_background_worker(self) -> None:
        """Start the asynchronous background memory extraction worker."""
        if self._ingest_queue is None:
            self._ingest_queue = asyncio.Queue()
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(
                self._ingest_worker_loop(),
                name="memory-async-ingestion-worker",
            )

    async def stop_background_worker(self) -> None:
        """Drain or cancel the background memory extraction worker cleanly."""
        if self._worker_task is not None:
            if self._ingest_queue is not None:
                with suppress(asyncio.TimeoutError, Exception):
                    await asyncio.wait_for(self._ingest_queue.join(), timeout=2.0)
            self._worker_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._worker_task
            self._worker_task = None

    async def flush_pending_ingestions(self, timeout: float = 5.0) -> None:
        """Wait until all currently queued session memory extractions finish."""
        if self._redis is not None and self._session_adapter is not None:
            deadline = asyncio.get_running_loop().time() + timeout
            queue_key = self._redis.MEMORY_INGEST_QUEUE_KEY
            while asyncio.get_running_loop().time() < deadline:
                qlen = await self._redis.client.llen(queue_key)
                if qlen == 0 and self._inflight_ingestions == 0:
                    return
                await asyncio.sleep(0.05)
        if self._ingest_queue is not None:
            await asyncio.wait_for(self._ingest_queue.join(), timeout=timeout)

    @staticmethod
    def _session_cursor_key(app_name: str, user_id: str, session_id: str) -> str:
        return f"agui:memory:session_cursor:{app_name}:{user_id}:{session_id}"

    async def _ingest_session_incremental(self, session: ADKSession) -> None:
        """Ingest only new post-rewind events via `add_events_to_memory` when cursor matches."""
        live_events = _filter_live_events(session.events or [])
        if not live_events:
            return
        cursor_key = (
            self._session_cursor_key(session.app_name, session.user_id, session.id)
            if self._redis is not None
            else None
        )
        delta_events: Optional[list[ADKEvent]] = None
        if cursor_key is not None:
            with suppress(Exception):
                raw_cursor = await self._redis.client.get(cursor_key)
                cursor_id = (
                    raw_cursor.decode("utf-8")
                    if isinstance(raw_cursor, bytes)
                    else str(raw_cursor)
                    if raw_cursor
                    else None
                )
                if cursor_id:
                    event_ids = [getattr(ev, "id", None) for ev in live_events]
                    if cursor_id in event_ids:
                        idx = event_ids.index(cursor_id)
                        delta_events = live_events[idx + 1 :]
        if delta_events is not None:
            if not delta_events:
                return
            await self.add_events_to_memory(
                app_name=session.app_name,
                user_id=session.user_id,
                events=delta_events,
                session_id=session.id,
            )
        else:
            await self.add_session_to_memory(session)
        latest_id = getattr(live_events[-1], "id", None)
        if cursor_key is not None and latest_id:
            with suppress(Exception):
                await self._redis.client.setex(cursor_key, 86400 * 7, str(latest_id))

    async def enqueue_session_ingestion(self, session: ADKSession) -> None:
        """Enqueue a session for non-blocking background memory extraction."""
        if not self._settings.memory_async_background:
            await self._ingest_session_incremental(session)
            return
        if self._redis is not None and self._session_adapter is not None:
            payload = json.dumps(
                {
                    "app_name": session.app_name,
                    "user_id": session.user_id,
                    "session_id": session.id,
                }
            )
            await self._redis.client.rpush(self._redis.MEMORY_INGEST_QUEUE_KEY, payload)
            if self._settings.enable_background_workers and (
                self._worker_task is None or self._worker_task.done()
            ):
                self.start_background_worker()
            return
        if self._ingest_queue is None or self._worker_task is None or self._worker_task.done():
            self.start_background_worker()
        assert self._ingest_queue is not None
        await self._ingest_queue.put(session)

    async def _ingest_worker_loop(self) -> None:
        if self._redis is not None and self._session_adapter is not None:
            queue_key = self._redis.MEMORY_INGEST_QUEUE_KEY
            while True:
                try:
                    popped = await self._redis.client.blpop(queue_key, timeout=1)
                    if not popped:
                        continue
                    _key, raw = popped
                    self._inflight_ingestions += 1
                    try:
                        ref = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else str(raw))
                        adk_sess = await self._session_adapter.adk_db_service.get_session(
                            app_name=str(ref["app_name"]),
                            user_id=str(ref["user_id"]),
                            session_id=str(ref["session_id"]),
                            config=None,
                        )
                        if adk_sess is not None:
                            await self._ingest_session_incremental(adk_sess)
                    except Exception as exc:
                        logger.warning("Durable Redis memory ingestion failed: %s", exc)
                    finally:
                        self._inflight_ingestions = max(0, self._inflight_ingestions - 1)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Redis memory queue poll error: %s", exc)
                    await asyncio.sleep(0.5)

        assert self._ingest_queue is not None
        while True:
            session = await self._ingest_queue.get()
            try:
                await self._ingest_session_incremental(session)
            except Exception as exc:
                logger.warning("Async memory ingestion failed for session %s: %s", session.id, exc)
            finally:
                self._ingest_queue.task_done()

    async def _resolve_byok_credentials(
        self,
        *,
        app_id: Optional[uuid.UUID],
        provider: str,
    ) -> tuple[Optional[str], Optional[str]]:
        if app_id is None or self._credential_vault is None:
            return None, None
        provider_key = provider.lower()
        async with self._db.session(app_id=app_id) as db_session:
            cred = await db_session.scalar(
                select(AppCredentialModel)
                .where(
                    AppCredentialModel.app_id == app_id,
                    AppCredentialModel.provider == provider_key,
                    AppCredentialModel.is_active.is_(True),
                )
                .order_by(AppCredentialModel.priority.asc(), AppCredentialModel.updated_at.desc())
                .limit(1)
            )
            if cred is None and provider_key in (
                "openai_native",
                "openai-native",
                "openai_responses",
                "openai-responses",
                "openai_compatible",
                "custom",
                "litellm",
            ):
                cred = await db_session.scalar(
                    select(AppCredentialModel)
                    .where(
                        AppCredentialModel.app_id == app_id,
                        AppCredentialModel.provider == "openai",
                        AppCredentialModel.is_active.is_(True),
                    )
                    .order_by(AppCredentialModel.priority.asc(), AppCredentialModel.updated_at.desc())
                    .limit(1)
                )
            if cred is None:
                return None, None
            return (
                self._credential_vault.decrypt_secret(cred.encrypted_api_key),
                cred.api_base,
            )

    async def _retry_embedding_call(
        self,
        coro_factory: Any,
        *,
        max_attempts: int = 3,
        initial_delay: float = 0.3,
    ) -> Any:
        """Retry transient embedding provider errors with exponential backoff."""
        delay = initial_delay
        for attempt in range(1, max_attempts + 1):
            try:
                return await coro_factory()
            except Exception as exc:
                status_code = getattr(exc, "status_code", None) or getattr(exc, "code", None)
                try:
                    code_int = int(status_code) if status_code is not None else None
                except (TypeError, ValueError):
                    code_int = None
                msg_lower = str(exc).lower()
                is_non_retriable_status = code_int in (400, 401, 403, 404, 422)
                is_transient = not is_non_retriable_status and (
                    isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError, OSError))
                    or code_int in (429, 500, 502, 503, 504)
                    or any(
                        token in msg_lower
                        for token in (
                            "rate limit",
                            "429",
                            "temporarily unavailable",
                            "resource exhausted",
                            "overloaded",
                            "503",
                            "502",
                            "504",
                            "500",
                            "timeout",
                            "timed out",
                            "connection reset",
                        )
                    )
                )
                if not is_transient or attempt >= max_attempts:
                    raise
                logger.warning(
                    "Transient embedding error (attempt %d/%d), retrying in %.2fs: %s",
                    attempt,
                    max_attempts,
                    delay,
                    exc,
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2.0, 2.0)

    async def compute_embeddings_batch_async(
        self,
        texts: Sequence[str],
        *,
        app_id: Optional[uuid.UUID] = None,
        raise_on_error: bool = False,
        task_type: Optional[str] = None,
        title: Optional[str] = None,
    ) -> list[list[float]]:
        """Compute vector embeddings in batch using configured provider/BYOK or local hash fallback."""
        items = [str(t) for t in texts]
        if not items:
            return []
        provider = (self._settings.embedding_provider or "local").strip().lower()
        if provider not in ("gemini", "openai", "openai_compatible", "litellm"):
            return [compute_semantic_embedding(t) for t in items]

        def _handle_failure(message: str, exc: Optional[Exception] = None) -> list[list[float]]:
            if raise_on_error:
                if exc is not None:
                    raise DomainError(f"Embedding provider '{provider}' failed: {message}") from exc
                raise DomainError(f"Embedding provider '{provider}' failed: {message}")
            if exc is not None:
                logger.warning("%s fallback to local hash: %s", provider, exc)
            else:
                logger.warning("%s; using local hash fallback", message)
            return [compute_semantic_embedding(t) for t in items]

        byok_key, byok_base = await self._resolve_byok_credentials(
            app_id=app_id,
            provider=provider,
        )
        batch_size = 32
        if provider == "gemini":
            api_key = self._settings.embedding_api_key or byok_key or self._settings.google_api_key
            api_base = (
                self._settings.embedding_api_base
                or byok_base
                or (None if byok_key else self._settings.google_api_base)
            )
            if not api_key:
                return _handle_failure("Gemini embedding configured without API key")
            try:
                client = self._get_gemini_client(api_key, api_base=api_base)
                model_id = self._settings.embedding_model or "gemini-embedding-001"
                embed_cfg: Optional[types.EmbedContentConfig] = None
                if task_type:
                    cfg_kwargs: dict[str, Any] = {"task_type": task_type}
                    if task_type == "RETRIEVAL_DOCUMENT" and title:
                        cfg_kwargs["title"] = title
                    embed_cfg = types.EmbedContentConfig(**cfg_kwargs)
                all_embeddings: list[list[float]] = []
                for start in range(0, len(items), batch_size):
                    batch_items = items[start : start + batch_size]
                    call_kwargs: dict[str, Any] = {
                        "model": model_id,
                        "contents": batch_items if len(batch_items) > 1 else batch_items[0],
                    }
                    if embed_cfg is not None:
                        call_kwargs["config"] = embed_cfg
                    resp = await self._retry_embedding_call(
                        lambda kw=call_kwargs: client.aio.models.embed_content(**kw)
                    )
                    embs = getattr(resp, "embeddings", None) or []
                    if len(embs) != len(batch_items) or not all(
                        getattr(e, "values", None) for e in embs
                    ):
                        return _handle_failure(
                            f"Gemini returned invalid embedding batch "
                            f"(expected {len(batch_items)}, got {len(embs)})"
                        )
                    all_embeddings.extend([float(v) for v in e.values] for e in embs)
                if len(all_embeddings) == len(items):
                    return all_embeddings
                return _handle_failure(
                    f"Gemini returned incomplete embeddings (expected {len(items)}, got {len(all_embeddings)})"
                )
            except DomainError:
                raise
            except Exception as exc:
                return _handle_failure(str(exc), exc=exc)
        elif provider in ("openai", "openai_compatible"):
            if not self._settings.embedding_model:
                return _handle_failure(
                    f"Embedding provider '{provider}' requires SAAS_AGENT_EMBEDDING_MODEL"
                )
            try:
                import openai

                api_key = (
                    self._settings.embedding_api_key
                    or byok_key
                    or self._settings.openai_api_key
                )
                api_base = (
                    self._settings.embedding_api_base
                    or byok_base
                    or self._settings.openai_api_base
                )
                if not api_key:
                    return _handle_failure("OpenAI embedding configured without API key")
                client_kwargs: dict[str, Any] = {
                    "api_key": api_key,
                    "timeout": 30.0,
                }
                if api_base:
                    client_kwargs["base_url"] = api_base
                async with openai.AsyncOpenAI(**client_kwargs) as client:
                    all_embeddings = []
                    for start in range(0, len(items), batch_size):
                        batch_items = items[start : start + batch_size]
                        resp = await self._retry_embedding_call(
                            lambda bi=batch_items: client.embeddings.create(
                                model=self._settings.embedding_model,
                                input=bi,
                            )
                        )
                        data = getattr(resp, "data", None) or []
                        if len(data) != len(batch_items) or not all(
                            getattr(d, "embedding", None) for d in data
                        ):
                            return _handle_failure(
                                f"OpenAI returned invalid embedding batch "
                                f"(expected {len(batch_items)}, got {len(data)})"
                            )
                        all_embeddings.extend(
                            [float(v) for v in d.embedding] for d in data
                        )
                    if len(all_embeddings) == len(items):
                        return all_embeddings
                    return _handle_failure(
                        f"OpenAI returned incomplete embeddings (expected {len(items)}, got {len(all_embeddings)})"
                    )
            except DomainError:
                raise
            except Exception as exc:
                return _handle_failure(str(exc), exc=exc)
        elif provider == "litellm":
            if not self._settings.embedding_model:
                return _handle_failure(
                    "Embedding provider 'litellm' requires SAAS_AGENT_EMBEDDING_MODEL"
                )
            try:
                import litellm

                base_kwargs: dict[str, Any] = {
                    "model": self._settings.embedding_model,
                }
                api_key = (
                    self._settings.embedding_api_key
                    or byok_key
                    or self._settings.openai_api_key
                )
                api_base = (
                    self._settings.embedding_api_base
                    or byok_base
                    or self._settings.openai_api_base
                )
                if api_key:
                    base_kwargs["api_key"] = api_key
                if api_base:
                    base_kwargs["api_base"] = api_base
                    base_kwargs["custom_llm_provider"] = "openai"
                all_embeddings = []
                for start in range(0, len(items), batch_size):
                    batch_items = items[start : start + batch_size]
                    call_kwargs = {**base_kwargs, "input": batch_items}
                    resp = await self._retry_embedding_call(
                        lambda kw=call_kwargs: litellm.aembedding(**kw)
                    )
                    data = getattr(resp, "data", None) or []
                    if len(data) != len(batch_items) or not all(
                        isinstance(d, Mapping) and d.get("embedding") for d in data
                    ):
                        return _handle_failure(
                            f"LiteLLM returned invalid embedding batch "
                            f"(expected {len(batch_items)}, got {len(data)})"
                        )
                    all_embeddings.extend(
                        [float(v) for v in d["embedding"]] for d in data
                    )
                if len(all_embeddings) == len(items):
                    return all_embeddings
                return _handle_failure(
                    f"LiteLLM returned incomplete embeddings (expected {len(items)}, got {len(all_embeddings)})"
                )
            except DomainError:
                raise
            except Exception as exc:
                return _handle_failure(str(exc), exc=exc)
        return [compute_semantic_embedding(t) for t in items]

    async def compute_embedding_async(
        self,
        text: str,
        *,
        app_id: Optional[uuid.UUID] = None,
        raise_on_error: bool = False,
        task_type: Optional[str] = None,
        title: Optional[str] = None,
    ) -> list[float]:
        """Compute semantic vector embedding using configured provider/BYOK or local hash fallback."""
        res = await self.compute_embeddings_batch_async(
            [text],
            app_id=app_id,
            raise_on_error=raise_on_error,
            task_type=task_type,
            title=title,
        )
        return res[0] if res else compute_semantic_embedding(text)

    async def extract_categorized_facts_async(
        self,
        events: Sequence[ADKEvent],
        *,
        app_id: Optional[uuid.UUID] = None,
        agent_id: Optional[uuid.UUID] = None,
        memory_topics: Optional[Sequence[Any]] = None,
    ) -> list[tuple[str, Optional[str]]]:
        """Extract `(fact, category)` pairs via ADK `resolve_adk_model` or deterministic rule extractor."""
        live_events = _filter_live_events(events)
        base_facts = extract_facts_from_events(live_events)
        if not base_facts:
            return []
        if (self._settings.memory_extraction_mode or "llm").strip().lower() == "llm":
            labeled_turns = _extract_labeled_turns_from_events(live_events) or base_facts
            model_provider = self._settings.default_model_provider
            model_name = self._settings.default_model_name
            agent_row = None
            if app_id is not None:
                async with self._db.session(app_id=app_id) as db_session:
                    if agent_id is not None:
                        agent_row = await db_session.scalar(
                            select(AgentModel).where(
                                AgentModel.id == agent_id,
                                AgentModel.app_id == app_id,
                            )
                        )
                    if agent_row is not None:
                        model_provider = agent_row.model_provider
                        model_name = agent_row.model_name
                    else:
                        model_provider, model_name = await resolve_app_default_model(
                            db_session,
                            app_id=app_id,
                            settings=self._settings,
                        )

            raw_topics: Any = memory_topics
            if raw_topics is None and agent_row is not None:
                raw_topics = (agent_row.config or {}).get("memory_topics")
            try:
                topics = normalize_memory_topics(raw_topics)
            except DomainError as exc:
                logger.warning("Ignoring invalid agent memory_topics during extraction: %s", exc)
                topics = []
            allowed_labels = {label for label, _ in topics}

            byok_key, byok_base = await self._resolve_byok_credentials(
                app_id=app_id,
                provider=model_provider,
            )
            distilled: list[tuple[str, Optional[str]]] = []
            seen_distilled: set[str] = set()
            saw_explicit_none = False
            batch_size = 30
            try:
                adk_llm = resolve_adk_model(
                    model_provider=model_provider,
                    model_name=model_name,
                    api_key=byok_key,
                    api_base=byok_base,
                    settings=self._settings,
                )
                for start in range(0, len(labeled_turns), batch_size):
                    chunk_turns = labeled_turns[start : start + batch_size]
                    if topics:
                        topic_lines = "\n".join(f"- {label}: {desc}" for label, desc in topics)
                        prompt = (
                            "Extract concise, standalone factual statements worth remembering long-term "
                            "about the user ONLY for the topics below. Ignore greetings, filler, or transient chatter. "
                            "Output one fact per line prefixed with its exact topic tag `[topic_label] fact text` "
                            "(in the same language as the conversation), or output NONE if nothing matches:\n"
                            f"Topics:\n{topic_lines}\n\n"
                            "Turns:\n" + "\n".join(f"- {f}" for f in chunk_turns)
                        )
                    else:
                        prompt = (
                            "Extract concise, standalone factual statements worth remembering long-term "
                            "about the user (identity, role, preferences, ongoing projects, decisions, "
                            "key Q&A facts) from these turns. Ignore greetings, filler, or transient chatter. "
                            "Output one standalone fact per line (in the same language as the conversation), "
                            "or output NONE if nothing is worth remembering:\n"
                            + "\n".join(f"- {f}" for f in chunk_turns)
                        )
                    req = LlmRequest(
                        model=getattr(adk_llm, "model", model_name),
                        contents=[
                            types.Content(role="user", parts=[types.Part.from_text(text=prompt)])
                        ],
                    )
                    raw_chunks: list[str] = []
                    async for llm_resp in adk_llm.generate_content_async(req, stream=False):
                        usage = getattr(llm_resp, "usage_metadata", None)
                        if usage is not None and app_id is not None:
                            tot = int(getattr(usage, "total_token_count", 0) or 0)
                            if tot > 0:
                                TOKENS_COUNTER.labels(
                                    app_id=str(app_id),
                                    model_provider=model_provider,
                                    token_type="memory_extract",
                                ).inc(tot)
                        content = getattr(llm_resp, "content", None)
                        for part in getattr(content, "parts", None) or ():
                            if getattr(part, "thought", False):
                                continue
                            if getattr(part, "text", None):
                                raw_chunks.append(str(part.text))
                    raw_text = "\n".join(raw_chunks).strip()
                    if raw_text.upper() == "NONE":
                        saw_explicit_none = True
                        continue
                    for line in raw_text.splitlines():
                        cleaned = line.lstrip("-*• ").strip()
                        if cleaned.upper() == "NONE":
                            saw_explicit_none = True
                            continue
                        cat: Optional[str] = None
                        if topics:
                            tag_match = _TAGGED_FACT_RE.match(cleaned)
                            if tag_match:
                                tag_label = tag_match.group(1).strip().lower()
                                tagged_body = tag_match.group(2).strip()
                                if tag_label in allowed_labels:
                                    cat = tag_label
                                cleaned = tagged_body
                        if len(cleaned) >= 6 and cleaned not in seen_distilled:
                            seen_distilled.add(cleaned)
                            distilled.append((cleaned, cat))
            except Exception as exc:
                logger.warning("ADK LLM memory fact extraction fallback to rule mode: %s", exc)

            if distilled:
                return distilled
            if saw_explicit_none:
                return []
        return [(fact, None) for fact in base_facts]

    async def extract_facts_async(
        self,
        events: Sequence[ADKEvent],
        *,
        app_id: Optional[uuid.UUID] = None,
        agent_id: Optional[uuid.UUID] = None,
    ) -> list[str]:
        """Extract facts via ADK `resolve_adk_model` (`BaseLlm`) or deterministic rule extractor."""
        pairs = await self.extract_categorized_facts_async(
            events,
            app_id=app_id,
            agent_id=agent_id,
        )
        return [fact for fact, _ in pairs]

    # ------------------------------------------------------------------
    # Explicit Tenant & User Memory Management API (CRUD + Search + Dedup)
    # ------------------------------------------------------------------
    async def upsert_user_memories_batch(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        items: Sequence[dict[str, Any]],
        agent_id: Optional[uuid.UUID] = None,
        source_conversation_id: Optional[uuid.UUID] = None,
        source_session_id: Optional[str] = None,
    ) -> list[MemoryRecordModel]:
        """Deduplicate, embed in batch, and upsert multiple user memories in a single DB transaction."""
        deduped: dict[str, dict[str, Any]] = {}
        for item in items:
            raw_content = str(item.get("content") or "").strip()
            if not raw_content:
                continue
            safety_reason = scan_memory_content(raw_content)
            if safety_reason is not None:
                logger.warning(
                    "Skipped unsafe memory entry in batch upsert app=%s user=%s: %s",
                    app_id,
                    user_id,
                    safety_reason,
                )
                continue
            c_hash = compute_content_hash(raw_content)
            existing_entry = deduped.get(c_hash)
            imp = float(item.get("importance", 1.0))
            meta = dict(item.get("metadata_json") or {})
            if existing_entry is None:
                deduped[c_hash] = {
                    "content": raw_content,
                    "hash": c_hash,
                    "category": str(item.get("category") or "general"),
                    "importance": imp,
                    "metadata_json": meta,
                }
            else:
                existing_entry["importance"] = max(existing_entry["importance"], imp)
                if meta:
                    existing_entry["metadata_json"].update(meta)

        if not deduped:
            return []

        ordered_entries = list(deduped.values())
        embeddings = await self.compute_embeddings_batch_async(
            [e["content"] for e in ordered_entries],
            app_id=app_id,
        )
        hashes = [e["hash"] for e in ordered_entries]
        now = utcnow()

        async with self._db.session(app_id=app_id) as db_session:
            existing_rows = (
                await db_session.scalars(
                    select(MemoryRecordModel).where(
                        MemoryRecordModel.app_id == app_id,
                        MemoryRecordModel.user_id == user_id,
                        MemoryRecordModel.content_hash.in_(hashes),
                    )
                )
            ).all()
            existing_by_hash = {r.content_hash: r for r in existing_rows}

            verified_agent_id: Optional[uuid.UUID] = None
            if agent_id is not None and len(existing_by_hash) < len(ordered_entries):
                agent_row = await db_session.scalar(
                    select(AgentModel.id).where(
                        AgentModel.id == agent_id,
                        AgentModel.app_id == app_id,
                    )
                )
                if agent_row is None:
                    agent_row = await db_session.scalar(
                        select(AgentAppBindingModel.agent_id).where(
                            AgentAppBindingModel.app_id == app_id,
                            AgentAppBindingModel.agent_id == agent_id,
                            AgentAppBindingModel.is_enabled.is_(True),
                        )
                    )
                verified_agent_id = agent_row

            results: list[MemoryRecordModel] = []
            for entry, emb in zip(ordered_entries, embeddings):
                rec = existing_by_hash.get(entry["hash"])
                if rec is not None:
                    rec.importance = max(rec.importance, entry["importance"])
                    rec.category = entry["category"] or rec.category
                    if entry["metadata_json"]:
                        rec.metadata_json = {**(rec.metadata_json or {}), **entry["metadata_json"]}
                    rec.updated_at = now
                    results.append(rec)
                else:
                    rec = MemoryRecordModel(
                        app_id=app_id,
                        user_id=user_id,
                        agent_id=verified_agent_id,
                        source_conversation_id=source_conversation_id,
                        source_session_id=source_session_id,
                        content=entry["content"],
                        content_hash=entry["hash"],
                        embedding=emb,
                        category=entry["category"],
                        importance=entry["importance"],
                        metadata_json=entry["metadata_json"],
                    )
                    db_session.add(rec)
                    results.append(rec)
            await db_session.flush()
            new_vec_rows = [
                (rec.id, rec.embedding or [])
                for rec in results
                if rec.content_hash not in existing_by_hash
            ]
            if new_vec_rows:
                await sync_pgvector_embeddings(
                    db_session,
                    table_name="memories",
                    rows=new_vec_rows,
                )
            return results

    async def upsert_user_memory(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        content: str,
        category: str = "general",
        importance: float = 1.0,
        agent_id: Optional[uuid.UUID] = None,
        source_conversation_id: Optional[uuid.UUID] = None,
        source_session_id: Optional[str] = None,
        metadata_json: Optional[dict[str, Any]] = None,
        strict_agent_check: bool = False,
    ) -> tuple[MemoryRecordModel, bool]:
        """Insert or deduplicate/update a memory item for `(app_id, user_id)`.

        Returns `(record, created_new)`.
        """
        safety_reason = scan_memory_content(content)
        if safety_reason is not None:
            raise DomainError(safety_reason)
        c_hash = compute_content_hash(content)
        embedding = await self.compute_embedding_async(content, app_id=app_id)

        async with self._db.session(app_id=app_id) as db_session:
            existing = await db_session.scalar(
                select(MemoryRecordModel).where(
                    MemoryRecordModel.app_id == app_id,
                    MemoryRecordModel.user_id == user_id,
                    MemoryRecordModel.content_hash == c_hash,
                )
            )
            if existing is not None:
                existing.importance = max(existing.importance, importance)
                existing.category = category or existing.category
                if metadata_json:
                    existing.metadata_json = {**existing.metadata_json, **metadata_json}
                existing.updated_at = utcnow()
                await db_session.flush()
                return existing, False

            verified_agent_id: Optional[uuid.UUID] = None
            if agent_id is not None:
                agent_row = await db_session.scalar(
                    select(AgentModel.id).where(
                        AgentModel.id == agent_id,
                        AgentModel.app_id == app_id,
                    )
                )
                if agent_row is None:
                    bound_row = await db_session.scalar(
                        select(AgentAppBindingModel.agent_id).where(
                            AgentAppBindingModel.app_id == app_id,
                            AgentAppBindingModel.agent_id == agent_id,
                            AgentAppBindingModel.is_enabled.is_(True),
                        )
                    )
                    agent_row = bound_row
                if agent_row is None and strict_agent_check:
                    raise ResourceNotFoundError("Agent", str(agent_id))
                verified_agent_id = agent_row

            record = MemoryRecordModel(
                app_id=app_id,
                user_id=user_id,
                agent_id=verified_agent_id,
                source_conversation_id=source_conversation_id,
                source_session_id=source_session_id,
                content=content.strip(),
                content_hash=c_hash,
                embedding=embedding,
                category=category,
                importance=importance,
                metadata_json=metadata_json or {},
            )
            db_session.add(record)
            await db_session.flush()
            await sync_pgvector_embeddings(
                db_session,
                table_name="memories",
                rows=[(record.id, embedding)],
            )
            return record, True

    async def update_user_memory(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        memory_id: uuid.UUID,
        content: str,
        category: Optional[str] = None,
        importance: Optional[float] = None,
        metadata_json: Optional[dict[str, Any]] = None,
    ) -> MemoryRecordModel:
        """Update an existing memory record and recompute its hash and vector embedding."""
        safety_reason = scan_memory_content(content)
        if safety_reason is not None:
            raise DomainError(safety_reason)
        async with self._db.session(app_id=app_id) as db_session:
            record = await db_session.scalar(
                select(MemoryRecordModel).where(
                    MemoryRecordModel.id == memory_id,
                    MemoryRecordModel.app_id == app_id,
                    MemoryRecordModel.user_id == user_id,
                )
            )
            if record is None:
                raise ResourceNotFoundError("Memory", str(memory_id))

            record.content = content.strip()
            record.content_hash = compute_content_hash(content)
            record.embedding = await self.compute_embedding_async(content, app_id=app_id)
            if category is not None:
                record.category = category
            if importance is not None:
                record.importance = importance
            if metadata_json is not None:
                record.metadata_json = metadata_json
            record.updated_at = utcnow()
            await db_session.flush()
            await sync_pgvector_embeddings(
                db_session,
                table_name="memories",
                rows=[(record.id, record.embedding or [])],
            )
            return record

    async def list_user_memories(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        category: Optional[str] = None,
        limit: int = 50,
    ) -> Sequence[MemoryRecordModel]:
        async with self._db.session(app_id=app_id) as db_session:
            stmt = (
                select(MemoryRecordModel)
                .where(
                    MemoryRecordModel.app_id == app_id,
                    MemoryRecordModel.user_id == user_id,
                )
                .order_by(desc(MemoryRecordModel.importance), desc(MemoryRecordModel.updated_at))
                .limit(limit)
            )
            if category:
                stmt = stmt.where(MemoryRecordModel.category == category)
            return (await db_session.scalars(stmt)).all()

    async def search_user_memories(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        query: str,
        top_k: int = 5,
        category: Optional[str] = None,
        agent_id: Optional[uuid.UUID] = None,
        prefer_agent_id: Optional[uuid.UUID] = None,
        exclude_categories: Optional[Sequence[str]] = None,
        pinned_categories: Optional[Sequence[str]] = None,
        pinned_limit: int = DEFAULT_PINNED_INSTRUCTIONS_LIMIT,
    ) -> list[tuple[MemoryRecordModel, float]]:
        """Semantic vector similarity + lexical + episodic recency hybrid retrieval scoped to `(app_id, user_id)`."""
        has_query = bool(query.strip())
        query_tokens = tokenize_hybrid_terms(query) if has_query else set()
        fts_limit = max(50, top_k * 10)
        semantic_limit = max(40, top_k * 8)

        base_filters = [
            MemoryRecordModel.app_id == app_id,
            MemoryRecordModel.user_id == user_id,
        ]
        if category:
            base_filters.append(MemoryRecordModel.category == category)
        elif exclude_categories:
            base_filters.append(MemoryRecordModel.category.notin_(list(exclude_categories)))
        if agent_id is not None:
            base_filters.append(MemoryRecordModel.agent_id == agent_id)

        by_id: dict[uuid.UUID, MemoryRecordModel] = {}
        pinned_rows: list[MemoryRecordModel] = []
        use_pgvector = False
        has_any_rows = False
        light_rows: list[tuple[uuid.UUID, list[float]]] = []

        async with self._db.session(app_id=app_id) as db_session:
            if pinned_categories and category is None and pinned_limit > 0:
                pinned_stmt = (
                    select(MemoryRecordModel)
                    .where(
                        *base_filters,
                        MemoryRecordModel.category.in_(list(pinned_categories)),
                    )
                    .order_by(
                        desc(MemoryRecordModel.updated_at),
                        desc(MemoryRecordModel.importance),
                    )
                    .limit(pinned_limit)
                )
                pinned_rows = list((await db_session.scalars(pinned_stmt)).all())

            if not has_query:
                stmt = (
                    select(MemoryRecordModel)
                    .where(*base_filters)
                    .order_by(
                        desc(MemoryRecordModel.importance),
                        desc(MemoryRecordModel.updated_at),
                    )
                    .limit(max(top_k, 20))
                )
                for row in (await db_session.scalars(stmt)).all():
                    by_id[row.id] = row
            else:
                ts_vec = func.to_tsvector("simple", MemoryRecordModel.content)
                ts_q = func.plainto_tsquery("simple", query)
                fts_stmt = (
                    select(MemoryRecordModel)
                    .where(*base_filters, ts_vec.op("@@")(ts_q))
                    .order_by(desc(func.ts_rank_cd(ts_vec, ts_q)))
                    .limit(fts_limit)
                )
                for row in (await db_session.scalars(fts_stmt)).all():
                    by_id[row.id] = row

                if len(by_id) < fts_limit and await supports_pg_trgm(db_session):
                    trgm_stmt = (
                        select(MemoryRecordModel)
                        .where(
                            *base_filters,
                            func.word_similarity(query, MemoryRecordModel.content) >= 0.2,
                        )
                        .order_by(desc(func.word_similarity(query, MemoryRecordModel.content)))
                        .limit(fts_limit)
                    )
                    for row in (await db_session.scalars(trgm_stmt)).all():
                        by_id.setdefault(row.id, row)

                use_pgvector = await supports_pgvector_table(db_session, "memories")
                if use_pgvector:
                    has_any_rows = bool(by_id) or (
                        await db_session.scalar(
                            select(MemoryRecordModel.id).where(*base_filters).limit(1)
                        )
                    ) is not None
                else:
                    light_stmt = (
                        select(MemoryRecordModel.id, MemoryRecordModel.embedding)
                        .where(*base_filters)
                        .order_by(
                            desc(MemoryRecordModel.importance),
                            desc(MemoryRecordModel.updated_at),
                        )
                        .limit(2000)
                    )
                    light_rows = [
                        (row_id, emb or [])
                        for row_id, emb in (await db_session.execute(light_stmt)).all()
                    ]
                    has_any_rows = bool(by_id) or bool(light_rows)

        max_results = max(top_k, len(pinned_rows))
        if has_query and not has_any_rows:
            return [(row, 1.0) for row in pinned_rows][:max_results]
        if not has_query and not by_id:
            return [(row, 1.0) for row in pinned_rows][:max_results]

        query_vec = (
            await self.compute_embedding_async(query, app_id=app_id)
            if has_query
            else []
        )

        if has_query:
            needed_ids: list[uuid.UUID] = []
            if use_pgvector and query_vec:
                sql_parts = [
                    "SELECT id FROM memories WHERE app_id = :app_id AND user_id = :user_id",
                    "AND embedding_vec IS NOT NULL AND vector_dims(embedding_vec) = :qdim",
                ]
                params: dict[str, Any] = {
                    "app_id": app_id,
                    "user_id": user_id,
                    "qdim": len(query_vec),
                    "qvec": format_pgvector_literal(query_vec),
                    "vlimit": semantic_limit,
                }
                if category:
                    sql_parts.append("AND category = :category")
                    params["category"] = category
                elif exclude_categories:
                    excl_placeholders: list[str] = []
                    for idx, excl_cat in enumerate(exclude_categories):
                        pkey = f"excl_cat_{idx}"
                        excl_placeholders.append(f":{pkey}")
                        params[pkey] = excl_cat
                    sql_parts.append(
                        f"AND category NOT IN ({', '.join(excl_placeholders)})"
                    )
                if agent_id is not None:
                    sql_parts.append("AND agent_id = :agent_id")
                    params["agent_id"] = agent_id
                sql_parts.append("ORDER BY embedding_vec <=> CAST(:qvec AS vector) LIMIT :vlimit")
                async with self._db.session(app_id=app_id) as db_session:
                    vec_rows = (
                        await db_session.execute(text(" ".join(sql_parts)), params)
                    ).scalars().all()
                    needed_ids.extend(r for r in vec_rows if r not in by_id)
                    if not by_id and not needed_ids:
                        fallback_stmt = (
                            select(MemoryRecordModel.id)
                            .where(*base_filters)
                            .order_by(
                                desc(MemoryRecordModel.importance),
                                desc(MemoryRecordModel.updated_at),
                            )
                            .limit(semantic_limit)
                        )
                        needed_ids.extend((await db_session.scalars(fallback_stmt)).all())
            elif light_rows:
                vec_scored = sorted(
                    (
                        (cosine_similarity(query_vec, emb), row_id)
                        for row_id, emb in light_rows
                    ),
                    reverse=True,
                )
                top_sem_ids = [row_id for _, row_id in vec_scored[:semantic_limit]]
                recent_ids = [row_id for row_id, _ in light_rows[: min(30, semantic_limit)]]
                seen_cand = set(by_id.keys())
                for cand_id in [*top_sem_ids, *recent_ids]:
                    if cand_id not in seen_cand:
                        seen_cand.add(cand_id)
                        needed_ids.append(cand_id)

            if needed_ids:
                async with self._db.session(app_id=app_id) as db_session:
                    extra_rows = (
                        await db_session.scalars(
                            select(MemoryRecordModel).where(
                                *base_filters,
                                MemoryRecordModel.id.in_(needed_ids),
                            )
                        )
                    ).all()
                    for row in extra_rows:
                        by_id[row.id] = row

        candidates = list(by_id.values())
        if not candidates:
            return [(row, 1.0) for row in pinned_rows][:max_results]

        now = utcnow()
        scored: list[tuple[MemoryRecordModel, float]] = []
        for item in candidates:
            vec_score = (
                cosine_similarity(query_vec, item.embedding or [])
                if has_query
                else 0.0
            )
            item_tokens = tokenize_hybrid_terms(item.content) if has_query else set()
            overlap = (
                len(query_tokens & item_tokens) / max(1, len(query_tokens))
                if query_tokens
                else 0.0
            )
            updated = item.updated_at or now
            age_days = max(0.0, (now - updated).total_seconds() / 86400.0)
            recency_score = math.exp(-age_days / 30.0)
            agent_boost = (
                0.08
                if prefer_agent_id is not None and item.agent_id == prefer_agent_id
                else 0.0
            )
            hybrid_score = (0.65 * vec_score) + (0.25 * overlap) + (0.10 * recency_score) + agent_boost
            if hybrid_score > 0.05 or not has_query:
                scored.append((item, round(hybrid_score, 4)))

        scored.sort(key=lambda pair: (pair[1], pair[0].importance), reverse=True)
        if not pinned_rows:
            return scored[:top_k]

        pinned_ids = {row.id for row in pinned_rows}
        merged: list[tuple[MemoryRecordModel, float]] = [(row, 1.0) for row in pinned_rows]
        for pair in scored:
            if pair[0].id not in pinned_ids:
                merged.append(pair)
        return merged[:max_results]

    async def merge_user_memories(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        memory_ids: Sequence[uuid.UUID],
        merged_content: Optional[str] = None,
        category: Optional[str] = None,
        importance: Optional[float] = None,
    ) -> MemoryRecordModel:
        """Consolidate multiple memories owned by `(app_id, user_id)` into one deduplicated record."""
        unique_ids = list(dict.fromkeys(memory_ids))
        if len(unique_ids) < 2:
            raise ValueError("At least 2 distinct memory_ids are required to merge")

        async with self._db.session(app_id=app_id) as db_session:
            rows = (
                await db_session.scalars(
                    select(MemoryRecordModel).where(
                        MemoryRecordModel.app_id == app_id,
                        MemoryRecordModel.user_id == user_id,
                        MemoryRecordModel.id.in_(unique_ids),
                    )
                )
            ).all()
            if len(rows) != len(unique_ids):
                found = {r.id for r in rows}
                missing = next(str(mid) for mid in unique_ids if mid not in found)
                raise ResourceNotFoundError("Memory", missing)

            row_map = {r.id: r for r in rows}
            ordered = [row_map[mid] for mid in unique_ids]
            final_content = (
                merged_content.strip()
                if merged_content and merged_content.strip()
                else "\n".join(dict.fromkeys(r.content.strip() for r in ordered if r.content.strip()))
            )
            safety_reason = scan_memory_content(final_content)
            if safety_reason is not None:
                raise DomainError(safety_reason)
            final_category = category or ordered[0].category
            final_importance = (
                importance if importance is not None else max(r.importance for r in ordered)
            )
            merged_meta: dict[str, Any] = {}
            for r in ordered:
                if r.metadata_json:
                    merged_meta.update(r.metadata_json)
            merged_meta["merged_from"] = [str(mid) for mid in unique_ids]

            c_hash = compute_content_hash(final_content)
            embedding = await self.compute_embedding_async(final_content, app_id=app_id)

            await db_session.execute(
                delete(MemoryRecordModel).where(
                    MemoryRecordModel.app_id == app_id,
                    MemoryRecordModel.user_id == user_id,
                    MemoryRecordModel.id.in_(unique_ids),
                )
            )
            await db_session.flush()

            existing_same_hash = await db_session.scalar(
                select(MemoryRecordModel).where(
                    MemoryRecordModel.app_id == app_id,
                    MemoryRecordModel.user_id == user_id,
                    MemoryRecordModel.content_hash == c_hash,
                )
            )
            if existing_same_hash is not None:
                existing_same_hash.importance = max(existing_same_hash.importance, final_importance)
                existing_same_hash.category = final_category
                existing_same_hash.metadata_json = {
                    **(existing_same_hash.metadata_json or {}),
                    **merged_meta,
                }
                existing_same_hash.updated_at = utcnow()
                await db_session.flush()
                return existing_same_hash

            merged_rec = MemoryRecordModel(
                app_id=app_id,
                user_id=user_id,
                agent_id=ordered[0].agent_id,
                source_conversation_id=ordered[0].source_conversation_id,
                source_session_id=ordered[0].source_session_id,
                content=final_content,
                content_hash=c_hash,
                embedding=embedding,
                category=final_category,
                importance=final_importance,
                metadata_json=merged_meta,
            )
            db_session.add(merged_rec)
            await db_session.flush()
            await sync_pgvector_embeddings(
                db_session,
                table_name="memories",
                rows=[(merged_rec.id, embedding)],
            )
            return merged_rec

    async def delete_user_memory(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        memory_id: uuid.UUID,
    ) -> bool:
        async with self._db.session(app_id=app_id) as db_session:
            res = await db_session.execute(
                delete(MemoryRecordModel).where(
                    MemoryRecordModel.id == memory_id,
                    MemoryRecordModel.app_id == app_id,
                    MemoryRecordModel.user_id == user_id,
                )
            )
            return (res.rowcount or 0) > 0

    async def purge_rewound_session_memories(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        source_session_id: str,
        rewound_invocation_ids: set[str],
        rewind_cutoff_timestamp: Optional[float] = None,
    ) -> int:
        """Delete session-derived memories produced by rewound invocations."""
        if not rewound_invocation_ids and rewind_cutoff_timestamp is None:
            return 0
        async with self._db.session(app_id=app_id) as db_session:
            rows = (
                await db_session.scalars(
                    select(MemoryRecordModel).where(
                        MemoryRecordModel.app_id == app_id,
                        MemoryRecordModel.user_id == user_id,
                        MemoryRecordModel.source_session_id == source_session_id,
                    )
                )
            ).all()
            to_delete: list[uuid.UUID] = []
            for row in rows:
                meta = row.metadata_json if isinstance(row.metadata_json, dict) else {}
                src_invs = meta.get("source_invocation_ids")
                if isinstance(src_invs, list) and src_invs:
                    if any(str(inv) in rewound_invocation_ids for inv in src_invs):
                        to_delete.append(row.id)
                elif (
                    rewind_cutoff_timestamp is not None
                    and row.created_at is not None
                    and row.created_at.timestamp() >= rewind_cutoff_timestamp
                ):
                    to_delete.append(row.id)
            if not to_delete:
                return 0
            res = await db_session.execute(
                delete(MemoryRecordModel).where(
                    MemoryRecordModel.app_id == app_id,
                    MemoryRecordModel.user_id == user_id,
                    MemoryRecordModel.id.in_(to_delete),
                )
            )
            return int(res.rowcount or 0)

    async def _llm_reconcile_memories(
        self,
        *,
        app_id: uuid.UUID,
        agent_id: Optional[uuid.UUID],
        existing_contents: Sequence[str],
        new_content: str,
    ) -> Optional[str]:
        """Use configured LLM to consolidate overlapping or conflicting memory facts."""
        if (self._settings.memory_extraction_mode or "llm").strip().lower() != "llm":
            return None
        async with self._db.session(app_id=app_id) as db_session:
            agent_row = None
            if agent_id is not None:
                agent_row = await db_session.scalar(
                    select(AgentModel).where(
                        AgentModel.id == agent_id,
                        AgentModel.app_id == app_id,
                    )
                )
            if agent_row is not None:
                model_provider = agent_row.model_provider
                model_name = agent_row.model_name
            else:
                model_provider, model_name = await resolve_app_default_model(
                    db_session,
                    app_id=app_id,
                    settings=self._settings,
                )
        if (model_provider or "").strip().lower() == "mock":
            return None
        byok_key, byok_base = await self._resolve_byok_credentials(
            app_id=app_id,
            provider=model_provider,
        )
        try:
            adk_llm = resolve_adk_model(
                model_provider=model_provider,
                model_name=model_name,
                api_key=byok_key,
                api_base=byok_base,
                settings=self._settings,
            )
            prompt = (
                "Consolidate these related user memory statements into a single concise, accurate, "
                "non-redundant factual statement (in the same language). If the newest statement "
                "updates or contradicts an older one, keep the newest state and discard obsolete facts. "
                "If the newest statement explicitly asks to forget, delete, or stop applying the "
                "existing memory/instruction with no replacement preference, output ONLY the exact word REVOKE. "
                "Output only the consolidated statement:\n"
                + "\n".join(f"- Existing: {c}" for c in existing_contents)
                + f"\n- Newest: {new_content}"
            )
            req = LlmRequest(
                model=getattr(adk_llm, "model", model_name),
                contents=[
                    types.Content(role="user", parts=[types.Part.from_text(text=prompt)])
                ],
            )
            chunks: list[str] = []
            async for llm_resp in adk_llm.generate_content_async(req, stream=False):
                content = getattr(llm_resp, "content", None)
                for part in getattr(content, "parts", None) or ():
                    if getattr(part, "thought", False):
                        continue
                    if getattr(part, "text", None):
                        chunks.append(str(part.text))
            merged = " ".join(line.strip() for line in "".join(chunks).splitlines() if line.strip()).strip()
            if merged.upper() == REVOKE_MEMORY_SENTINEL:
                return REVOKE_MEMORY_SENTINEL
            return merged if len(merged) >= 6 else None
        except Exception as exc:
            logger.warning("LLM memory consolidation fallback to deterministic merge: %s", exc)
            return None

    async def _consolidate_inserted_memories(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        agent_id: Optional[uuid.UUID],
        inserted: Sequence[MemoryRecordModel],
    ) -> None:
        """Consolidate newly inserted memories against semantically related existing records."""
        for rec in inserted:
            matches = await self.search_user_memories(
                app_id=app_id,
                user_id=user_id,
                query=rec.content,
                top_k=5,
            )
            near_recs = [
                candidate
                for candidate, score in matches
                if candidate.id != rec.id and score >= 0.62
            ][:3]
            if not near_recs:
                continue
            reconciled_text = await self._llm_reconcile_memories(
                app_id=app_id,
                agent_id=agent_id,
                existing_contents=[c.content for c in near_recs],
                new_content=rec.content,
            )
            if reconciled_text == REVOKE_MEMORY_SENTINEL:
                revoked_ids = [rec.id, *(c.id for c in near_recs)]
                deleted_count = 0
                for mid in revoked_ids:
                    with suppress(ResourceNotFoundError):
                        await self.delete_user_memory(
                            app_id=app_id,
                            user_id=user_id,
                            memory_id=mid,
                        )
                        deleted_count += 1
                logger.info(
                    "Revoked %d memory record(s) for app=%s user=%s",
                    deleted_count,
                    app_id,
                    user_id,
                )
                continue
            try:
                await self.merge_user_memories(
                    app_id=app_id,
                    user_id=user_id,
                    memory_ids=[rec.id, *(c.id for c in near_recs)],
                    merged_content=reconciled_text,
                    category=rec.category,
                    importance=max(rec.importance, *(c.importance for c in near_recs)),
                )
            except (ResourceNotFoundError, ValueError):
                pass

    # ------------------------------------------------------------------
    # ADK BaseMemoryService Standard Interface Implementation
    # ------------------------------------------------------------------
    @staticmethod
    def _event_provenance_metadata(events: Sequence[ADKEvent]) -> dict[str, Any]:
        inv_ids: list[str] = []
        seen: set[str] = set()
        max_ts = 0.0
        for ev in events:
            inv_id = getattr(ev, "invocation_id", None)
            if isinstance(inv_id, str) and inv_id and inv_id not in seen:
                seen.add(inv_id)
                inv_ids.append(inv_id)
            ts = getattr(ev, "timestamp", None)
            if isinstance(ts, (int, float)) and ts > max_ts:
                max_ts = float(ts)
        meta: dict[str, Any] = {}
        if inv_ids:
            meta["source_invocation_ids"] = inv_ids
        if max_ts > 0.0:
            meta["source_max_timestamp"] = max_ts
        return meta

    async def add_session_to_memory(self, session: ADKSession) -> None:
        app_id, user_id, agent_id = parse_adk_scope(
            session.app_name, session.user_id
        )
        live_events = _filter_live_events(session.events or [])
        categorized = await self.extract_categorized_facts_async(
            live_events,
            app_id=app_id,
            agent_id=agent_id,
        )
        if not categorized:
            return
        prov_meta = self._event_provenance_metadata(live_events)
        inserted = await self.upsert_user_memories_batch(
            app_id=app_id,
            user_id=user_id,
            agent_id=agent_id,
            source_session_id=session.id,
            items=[
                {
                    "content": fact,
                    "category": cat or "session_extract",
                    "metadata_json": dict(prov_meta),
                }
                for fact, cat in categorized
            ],
        )
        if self._settings.memory_auto_consolidate and inserted:
            await self._consolidate_inserted_memories(
                app_id=app_id,
                user_id=user_id,
                agent_id=agent_id,
                inserted=inserted,
            )

    async def add_events_to_memory(
        self,
        *,
        app_name: str,
        user_id: str,
        events: Sequence[ADKEvent],
        session_id: str | None = None,
        custom_metadata: Mapping[str, object] | None = None,
    ) -> None:
        app_id, parsed_uid, agent_id = parse_adk_scope(app_name, user_id)
        live_events = _filter_live_events(events)
        categorized = await self.extract_categorized_facts_async(
            live_events,
            app_id=app_id,
            agent_id=agent_id,
        )
        if not categorized:
            return
        meta = {**self._event_provenance_metadata(live_events), **(dict(custom_metadata) if custom_metadata else {})}
        inserted = await self.upsert_user_memories_batch(
            app_id=app_id,
            user_id=parsed_uid,
            agent_id=agent_id,
            source_session_id=session_id,
            items=[
                {
                    "content": fact,
                    "category": cat or "event_delta",
                    "metadata_json": dict(meta),
                }
                for fact, cat in categorized
            ],
        )
        if self._settings.memory_auto_consolidate and inserted:
            await self._consolidate_inserted_memories(
                app_id=app_id,
                user_id=parsed_uid,
                agent_id=agent_id,
                inserted=inserted,
            )

    async def add_memory(
        self,
        *,
        app_name: str,
        user_id: str,
        memories: Sequence[MemoryEntry],
        custom_metadata: Mapping[str, object] | None = None,
    ) -> None:
        app_id, parsed_uid, agent_id = parse_adk_scope(app_name, user_id)
        base_meta = dict(custom_metadata) if custom_metadata else {}
        batch_items: list[dict[str, Any]] = []
        consolidate_requested = bool(base_meta.get("enable_consolidation", False))
        for entry in memories:
            parts_text = []
            if entry.content and entry.content.parts:
                for p in entry.content.parts:
                    if getattr(p, "thought", False):
                        continue
                    if getattr(p, "text", None):
                        parts_text.append(p.text)
            text_val = "\n".join(parts_text).strip()
            if not text_val:
                continue
            merged_meta = {**base_meta, **(entry.custom_metadata or {})}
            if merged_meta.get("enable_consolidation"):
                consolidate_requested = True
            if getattr(entry, "id", None):
                merged_meta.setdefault("adk_entry_id", str(entry.id))
            if getattr(entry, "author", None):
                merged_meta.setdefault("author", str(entry.author))
            if getattr(entry, "timestamp", None):
                merged_meta.setdefault("entry_timestamp", str(entry.timestamp))
            raw_imp = merged_meta.get("importance", 1.0)
            try:
                imp = float(raw_imp)
            except (TypeError, ValueError):
                imp = 1.0
            batch_items.append(
                {
                    "content": text_val,
                    "category": str(merged_meta.get("category") or "direct_entry")[:64],
                    "importance": max(0.0, min(10.0, imp)),
                    "metadata_json": merged_meta,
                }
            )
        inserted = await self.upsert_user_memories_batch(
            app_id=app_id,
            user_id=parsed_uid,
            agent_id=agent_id,
            items=batch_items,
        )
        if consolidate_requested and inserted:
            await self._consolidate_inserted_memories(
                app_id=app_id,
                user_id=parsed_uid,
                agent_id=agent_id,
                inserted=inserted,
            )

    async def search_memory(
        self,
        *,
        app_name: str,
        user_id: str,
        query: str,
    ) -> SearchMemoryResponse:
        app_id, parsed_uid, parsed_agent_id = parse_adk_scope(app_name, user_id)
        scope = (getattr(self._settings, "memory_agent_scope", None) or "shared").strip().lower()
        top_k = max(1, int(getattr(self._settings, "memory_search_top_k", 8) or 8))
        results = await self.search_user_memories(
            app_id=app_id,
            user_id=parsed_uid,
            query=query,
            top_k=top_k,
            agent_id=parsed_agent_id if scope == "agent_strict" else None,
            prefer_agent_id=parsed_agent_id if scope == "agent_boost" else None,
            exclude_categories=(USER_PROFILE_CATEGORY,),
            pinned_categories=(EXPLICIT_INSTRUCTIONS_CATEGORY,),
            pinned_limit=DEFAULT_PINNED_INSTRUCTIONS_LIMIT,
        )
        configured_max_chars = getattr(self._settings, "memory_preload_max_chars", None)
        max_chars = (
            self._preload_max_chars
            if self._preload_max_chars is not None
            else (
                int(configured_max_chars)
                if isinstance(configured_max_chars, int) and configured_max_chars > 0
                else DEFAULT_MEMORY_PRELOAD_MAX_CHARS
            )
        )
        entries: list[MemoryEntry] = []
        remaining = max_chars
        trimmed_count = 0
        for record, score in results:
            if getattr(record, "category", None) == USER_PROFILE_CATEGORY:
                continue
            if remaining <= 0:
                trimmed_count += 1
                continue
            text = str(record.content or "")
            if len(text) > remaining:
                if entries and remaining < _PRELOAD_MIN_FRAGMENT_CHARS:
                    trimmed_count += 1
                    break
                if remaining > len(_PRELOAD_TRUNCATED_SUFFIX):
                    text = (
                        text[: remaining - len(_PRELOAD_TRUNCATED_SUFFIX)].rstrip()
                        + _PRELOAD_TRUNCATED_SUFFIX
                    )
                else:
                    text = text[:remaining]
                trimmed_count += 1
            remaining -= len(text)
            entries.append(
                MemoryEntry(
                    id=str(record.id),
                    content=types.Content(
                        role="user",
                        parts=[types.Part.from_text(text=text)],
                    ),
                    author=str((record.metadata_json or {}).get("author") or "user"),
                    timestamp=record.updated_at.isoformat(),
                    custom_metadata={
                        "category": record.category,
                        "importance": record.importance,
                        "score": score,
                        **(record.metadata_json or {}),
                    },
                )
            )
        if trimmed_count:
            logger.info(
                "preload: trimmed %d memory entr(ies) to enforce %d-char budget",
                trimmed_count,
                max_chars,
            )
        return SearchMemoryResponse(memories=entries)

    async def delete_memory(
        self,
        *,
        app_name: str,
        user_id: str,
        memory_id: str | None = None,
    ) -> None:
        if not memory_id:
            return
        app_id, parsed_uid, _agent_id = parse_adk_scope(app_name, user_id)
        await self.delete_user_memory(
            app_id=app_id,
            user_id=parsed_uid,
            memory_id=uuid.UUID(memory_id),
        )

    # ------------------------------------------------------------------
    # Structured Cross-Session User Profile & Dream Review Consolidation
    # ------------------------------------------------------------------
    async def get_user_profile(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> Optional[UserProfileData]:
        """Return the authoritative structured `UserProfileData` for `(app_id, user_id)`."""
        async with self._db.session(app_id=app_id) as db_session:
            row = await db_session.scalar(
                select(MemoryRecordModel)
                .where(
                    MemoryRecordModel.app_id == app_id,
                    MemoryRecordModel.user_id == user_id,
                    MemoryRecordModel.category == USER_PROFILE_CATEGORY,
                )
                .order_by(desc(MemoryRecordModel.updated_at))
                .limit(1)
            )
            if row is None:
                return None
        meta = row.metadata_json or {}
        if isinstance(meta.get("profile"), Mapping):
            parsed = coerce_user_profile(meta["profile"])
            if parsed is not None:
                return parsed
        return coerce_user_profile(row.content)

    async def upsert_user_profile(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        profile: UserProfileData,
    ) -> MemoryRecordModel:
        """Safety-scan and atomically upsert the single authoritative user profile record."""
        flat_text = profile.to_summary_text()
        if not flat_text:
            raise DomainError("UserProfileData must not be empty")
        safety_reason = scan_memory_content(flat_text)
        if safety_reason is not None:
            raise DomainError(safety_reason)

        c_hash = compute_content_hash(flat_text)
        embedding = await self.compute_embedding_async(flat_text, app_id=app_id)
        now = utcnow()
        profile_meta = {"profile": profile.model_dump(), "kind": "structured_user_profile"}

        async with self._db.session(app_id=app_id) as db_session:
            existing = await db_session.scalar(
                select(MemoryRecordModel)
                .where(
                    MemoryRecordModel.app_id == app_id,
                    MemoryRecordModel.user_id == user_id,
                    MemoryRecordModel.category == USER_PROFILE_CATEGORY,
                )
                .order_by(desc(MemoryRecordModel.updated_at))
                .limit(1)
            )
            if existing is not None:
                existing.content = flat_text
                existing.content_hash = c_hash
                existing.embedding = embedding
                existing.importance = max(float(existing.importance or 0.0), 5.0)
                existing.metadata_json = {**(existing.metadata_json or {}), **profile_meta}
                existing.updated_at = now
                record = existing
            else:
                record = MemoryRecordModel(
                    app_id=app_id,
                    user_id=user_id,
                    content=flat_text,
                    content_hash=c_hash,
                    embedding=embedding,
                    category=USER_PROFILE_CATEGORY,
                    importance=5.0,
                    metadata_json=profile_meta,
                )
                db_session.add(record)
            await db_session.flush()
            await sync_pgvector_embeddings(
                db_session,
                table_name="memories",
                rows=[(record.id, embedding)],
            )
            return record

    async def list_active_memory_users(
        self,
        *,
        lookback_hours: int = 24,
        limit: int = 200,
    ) -> list[tuple[uuid.UUID, uuid.UUID]]:
        """Enumerate `(app_id, user_id)` pairs with updated memories within `lookback_hours`."""
        from datetime import timedelta

        cutoff = utcnow() - timedelta(hours=max(1, int(lookback_hours)))
        async with self._db.session(system=True) as db_session:
            stmt = (
                select(MemoryRecordModel.app_id, MemoryRecordModel.user_id)
                .where(
                    MemoryRecordModel.updated_at >= cutoff,
                    MemoryRecordModel.category != USER_PROFILE_CATEGORY,
                )
                .distinct()
                .limit(max(1, int(limit)))
            )
            rows = (await db_session.execute(stmt)).all()
        return [(r[0], r[1]) for r in rows]

    async def run_dream_review_for_user(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        lookback_hours: int = 24,
        memory_limit: int = 100,
        consolidate: bool = True,
        llm: Optional[Any] = None,
    ) -> dict[str, Any]:
        """Consolidate scattered memories and refresh structured `UserProfileData` for one user."""
        from datetime import timedelta

        cutoff = utcnow() - timedelta(hours=max(1, int(lookback_hours)))
        async with self._db.session(app_id=app_id) as db_session:
            rows = (
                await db_session.scalars(
                    select(MemoryRecordModel)
                    .where(
                        MemoryRecordModel.app_id == app_id,
                        MemoryRecordModel.user_id == user_id,
                        MemoryRecordModel.category != USER_PROFILE_CATEGORY,
                        MemoryRecordModel.updated_at >= cutoff,
                    )
                    .order_by(desc(MemoryRecordModel.importance), desc(MemoryRecordModel.updated_at))
                    .limit(max(1, int(memory_limit)))
                )
            ).all()
        if not rows:
            return {
                "status": "skipped",
                "reason": "no_memories",
                "app_id": str(app_id),
                "user_id": str(user_id),
                "profile_updated": False,
                "merged": 0,
                "deleted": 0,
            }

        valid_id_set = {str(r.id) for r in rows}
        existing_profile = await self.get_user_profile(app_id=app_id, user_id=user_id)
        parsed_profile: Optional[UserProfileData] = None
        merge_groups: list[list[str]] = []
        delete_ids: list[str] = []

        target_llm = llm
        if target_llm is None:
            try:
                async with self._db.session(app_id=app_id) as db_session:
                    provider_name, model_name = await resolve_app_default_model(
                        db_session,
                        app_id=app_id,
                        settings=self._settings,
                    )
                if provider_name and provider_name.lower() != "mock":
                    api_key, api_base = await self._resolve_byok_credentials(
                        app_id=app_id,
                        provider=provider_name,
                    )
                    target_llm = resolve_adk_model(
                        model_provider=provider_name,
                        model_name=model_name,
                        api_key=api_key,
                        api_base=api_base,
                        settings=self._settings,
                    )
            except Exception:
                logger.warning("Dream Review LLM resolution failed; using deterministic fallback", exc_info=True)
                target_llm = None

        if target_llm is not None:
            prompt = build_dream_review_prompt(existing_profile, rows)
            req = LlmRequest(
                model=str(getattr(target_llm, "model", "") or ""),
                contents=[types.Content(role="user", parts=[types.Part.from_text(text=prompt)])],
            )
            chunks: list[str] = []
            try:
                async for resp in target_llm.generate_content_async(req, stream=False):
                    content = getattr(resp, "content", None)
                    for part in getattr(content, "parts", None) or ():
                        if getattr(part, "thought", False):
                            continue
                        if getattr(part, "text", None):
                            chunks.append(str(part.text))
            except Exception:
                logger.warning("Dream Review LLM invocation failed; using deterministic fallback", exc_info=True)
            if chunks:
                parsed_profile, merge_groups, delete_ids = parse_dream_review_json(
                    "".join(chunks)
                )

        if parsed_profile is None:
            top_facts = [r.content.strip() for r in rows[:5] if r.content and r.content.strip()]
            parsed_profile = UserProfileData(
                summary=existing_profile.summary if existing_profile else "",
                role=existing_profile.role if existing_profile else "",
                working_style=existing_profile.working_style if existing_profile else "",
                interests=list(existing_profile.interests) if existing_profile else [],
                durable_facts=list(dict.fromkeys(top_facts)),
            )

        profile_updated = False
        if parsed_profile.to_summary_text():
            try:
                await self.upsert_user_profile(
                    app_id=app_id,
                    user_id=user_id,
                    profile=parsed_profile,
                )
                profile_updated = True
            except DomainError as exc:
                logger.warning("Dream Review skipped unsafe profile update: %s", exc)

        merged_count = 0
        deleted_count = 0
        consumed_ids: set[str] = set()
        if consolidate:
            for group in merge_groups:
                filtered = [mid for mid in dict.fromkeys(group) if mid in valid_id_set and mid not in consumed_ids]
                if len(filtered) < 2:
                    continue
                try:
                    await self.merge_user_memories(
                        app_id=app_id,
                        user_id=user_id,
                        memory_ids=[uuid.UUID(mid) for mid in filtered],
                    )
                    consumed_ids.update(filtered)
                    merged_count += 1
                except Exception:
                    logger.warning("Dream Review merge skipped for group=%s", filtered, exc_info=True)

            for raw_id in dict.fromkeys(delete_ids):
                if raw_id not in valid_id_set or raw_id in consumed_ids:
                    continue
                try:
                    await self.delete_user_memory(
                        app_id=app_id,
                        user_id=user_id,
                        memory_id=uuid.UUID(raw_id),
                    )
                    consumed_ids.add(raw_id)
                    deleted_count += 1
                except Exception:
                    logger.warning("Dream Review delete skipped for id=%s", raw_id, exc_info=True)

        return {
            "status": "completed",
            "app_id": str(app_id),
            "user_id": str(user_id),
            "profile_updated": profile_updated,
            "merged": merged_count,
            "deleted": deleted_count,
            "reviewed_count": len(rows),
        }

    async def run_dream_review_sweep(
        self,
        *,
        lookback_hours: int = 24,
        limit: int = 200,
        consolidate: bool = True,
    ) -> dict[str, Any]:
        """Run Dream Review across all active `(app_id, user_id)` pairs in the lookback window."""
        users = await self.list_active_memory_users(
            lookback_hours=lookback_hours,
            limit=limit,
        )
        results: list[dict[str, Any]] = []
        for app_id, user_id in users:
            res = await self.run_dream_review_for_user(
                app_id=app_id,
                user_id=user_id,
                lookback_hours=lookback_hours,
                consolidate=consolidate,
            )
            results.append(res)
        return {
            "users_reviewed": len(results),
            "profiles_updated": sum(1 for r in results if r.get("profile_updated")),
            "total_merged": sum(int(r.get("merged", 0)) for r in results),
            "total_deleted": sum(int(r.get("deleted", 0)) for r in results),
            "results": results,
        }


def create_memory_service(
    db_manager: DatabaseManager,
    *,
    settings: Optional[Settings] = None,
    credential_vault: Optional[CredentialVault] = None,
    redis_manager: Optional[Any] = None,
    session_adapter: Optional[Any] = None,
) -> BaseMemoryService:
    """Create the configured ADK `BaseMemoryService` backend."""
    cfg = settings or get_settings()
    backend = (cfg.memory_backend or "postgres").strip().lower()
    if backend == "postgres":
        return PostgresMemoryService(
            db_manager,
            settings=cfg,
            credential_vault=credential_vault,
            redis_manager=redis_manager,
            session_adapter=session_adapter,
        )
    if backend == "in_memory":
        if cfg.is_production:
            raise DomainError(
                "SAAS_AGENT_MEMORY_BACKEND='in_memory' is prohibited in production"
            )
        return InMemoryMemoryService()
    if backend == "vertex_rag":
        if not cfg.vertex_rag_corpus:
            raise DomainError(
                "SAAS_AGENT_MEMORY_BACKEND='vertex_rag' requires SAAS_AGENT_VERTEX_RAG_CORPUS"
            )
        from google.adk.memory.vertex_ai_rag_memory_service import (
            VertexAiRagMemoryService,
        )

        return VertexAiRagMemoryService(
            rag_corpus=cfg.vertex_rag_corpus,
            similarity_top_k=max(1, int(cfg.memory_search_top_k or 5)),
            project=cfg.vertex_memory_bank_project,
            location=cfg.vertex_memory_bank_location,
        )
    if backend == "vertex_memory_bank":
        if not (
            cfg.vertex_memory_bank_project
            and cfg.vertex_memory_bank_location
            and cfg.vertex_agent_engine_id
        ):
            raise DomainError(
                "SAAS_AGENT_MEMORY_BACKEND='vertex_memory_bank' requires "
                "SAAS_AGENT_VERTEX_MEMORY_BANK_PROJECT, "
                "SAAS_AGENT_VERTEX_MEMORY_BANK_LOCATION, and "
                "SAAS_AGENT_VERTEX_AGENT_ENGINE_ID"
            )
        from google.adk.memory.vertex_ai_memory_bank_service import (
            VertexAiMemoryBankService,
        )

        return VertexAiMemoryBankService(
            project=cfg.vertex_memory_bank_project,
            location=cfg.vertex_memory_bank_location,
            agent_engine_id=cfg.vertex_agent_engine_id,
        )
    raise DomainError(
        f"Unsupported SAAS_AGENT_MEMORY_BACKEND: '{cfg.memory_backend}'. "
        "Supported backends: postgres, in_memory, vertex_rag, vertex_memory_bank."
    )
