"""Stage 4 verification: SandboxPermissionPlugin, ask_parent, and SignedUrlRedactionPlugin."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from google.adk.models.llm_request import LlmRequest
from google.genai import types
import pytest

from saas_agent.agent_runtime.builtin_tools import BUILTIN_TOOL_REGISTRY
from saas_agent.agent_runtime.delegation import (
    _ACTIVE_SUBAGENT_CONTEXT,
    _HITL_RESURFACEABLE_TOOLS,
    _ActiveSubagentContext,
    ask_parent,
)
from saas_agent.agent_runtime.guardrails import (
    DEFAULT_PROTECTED_TOOL_SUBSTRINGS,
    REDACTED_SIGNED_URL_PLACEHOLDER,
    SANDBOX_PERMISSION_GRANTS_STATE_KEY,
    SandboxPermissionPlugin,
    SignedUrlRedactionPlugin,
    is_signed_download_url,
    redact_signed_urls_in_request,
)
from saas_agent.agent_runtime.plugins import build_plugin_from_spec, resolve_plugins
from saas_agent.sandbox.command_safety import (
    derive_command_prefix,
    matches_command_prefix,
    significant_tokens,
)


def test_command_prefix_derivation_and_matching() -> None:
    assert significant_tokens("gcloud --project=my-p compute instances delete vm1") == [
        "gcloud",
        "compute",
        "instances",
        "delete",
        "vm1",
    ]
    assert derive_command_prefix("gcloud --project=my-p compute instances delete vm1") == (
        "gcloud compute"
    )
    # Bare flag stops scanning so a flag value cannot impersonate a subcommand
    assert significant_tokens("kubectl -n delete get pods") == ["kubectl"]
    assert derive_command_prefix("kubectl -n delete get pods") == "kubectl"
    # Never unwrap sudo
    assert significant_tokens("sudo python3 -c 'print(1)'") == ["sudo", "python3"]
    assert derive_command_prefix("sudo python3 -c 'print(1)'") == "sudo python3"
    # Path binary yields binary only
    assert derive_command_prefix("./scripts/deploy.sh prod") == "./scripts/deploy.sh"

    assert matches_command_prefix("git --git-dir=/repo push --force origin main", "git push") is True
    assert matches_command_prefix("git push origin main", "git push") is True
    # Bare flag stops scanning so an unknown flag value cannot impersonate a subcommand
    assert matches_command_prefix("git --no-pager push --force origin main", "git push") is False
    assert matches_command_prefix("git status", "git push") is False
    assert matches_command_prefix("sudo git push --force", "git push") is False


@pytest.mark.asyncio
async def test_sandbox_permission_plugin_hitl_grants_and_substitution() -> None:
    plugin = SandboxPermissionPlugin()
    tool = SimpleNamespace(name="Execute")
    state: dict[str, object] = {}

    # 1. 'deny' command always hard-blocks immediately
    ctx_deny = SimpleNamespace(state=state, tool_confirmation=None, request_confirmation=MagicMock())
    res_deny = await plugin.before_tool_callback(
        tool=tool,  # type: ignore[arg-type]
        tool_args={"command": "rm -rf /"},
        tool_context=ctx_deny,  # type: ignore[arg-type]
    )
    assert isinstance(res_deny, dict) and res_deny.get("permission_denied") is True
    ctx_deny.request_confirmation.assert_not_called()

    # 2. 'ask' command prompts via ADK request_confirmation
    ctx_ask = SimpleNamespace(state=state, tool_confirmation=None, request_confirmation=MagicMock())
    res_ask = await plugin.before_tool_callback(
        tool=tool,  # type: ignore[arg-type]
        tool_args={"command": "git push --force origin main"},
        tool_context=ctx_ask,  # type: ignore[arg-type]
    )
    assert isinstance(res_ask, dict) and res_ask.get("confirmation_required") is True
    ctx_ask.request_confirmation.assert_called_once()
    payload = ctx_ask.request_confirmation.call_args.kwargs["payload"]
    assert payload["kind"] == "sandbox_permission"
    assert payload["proposed_prefixes"] == ["git push"]

    # 3. Declined confirmation blocks
    ctx_declined = SimpleNamespace(
        state=state,
        tool_confirmation=SimpleNamespace(confirmed=False, payload={}),
        request_confirmation=MagicMock(),
    )
    res_declined = await plugin.before_tool_callback(
        tool=tool,  # type: ignore[arg-type]
        tool_args={"command": "git push --force origin main"},
        tool_context=ctx_declined,  # type: ignore[arg-type]
    )
    assert isinstance(res_declined, dict) and res_declined.get("permission_denied") is True
    assert SANDBOX_PERMISSION_GRANTS_STATE_KEY not in state

    # 4. Session grant approval persists prefix and allows subsequent same-prefix commands
    ctx_grant = SimpleNamespace(
        state=state,
        tool_confirmation=SimpleNamespace(
            confirmed=True,
            payload={"choice": "Yes — allow `git push` this session"},
        ),
        request_confirmation=MagicMock(),
    )
    assert (
        await plugin.before_tool_callback(
            tool=tool,  # type: ignore[arg-type]
            tool_args={"command": "git push --force origin main"},
            tool_context=ctx_grant,  # type: ignore[arg-type]
        )
        is None
    )
    assert state[SANDBOX_PERMISSION_GRANTS_STATE_KEY] == ["git push"]

    ctx_subsequent = SimpleNamespace(state=state, tool_confirmation=None, request_confirmation=MagicMock())
    assert (
        await plugin.before_tool_callback(
            tool=tool,  # type: ignore[arg-type]
            tool_args={"command": "git --git-dir=/repo push --force origin dev"},
            tool_context=ctx_subsequent,  # type: ignore[arg-type]
        )
        is None
    )
    ctx_subsequent.request_confirmation.assert_not_called()

    # 5. Command substitution STILL prompts even with an active grant, and is not grantable
    ctx_subst = SimpleNamespace(state=state, tool_confirmation=None, request_confirmation=MagicMock())
    res_subst = await plugin.before_tool_callback(
        tool=tool,  # type: ignore[arg-type]
        tool_args={"command": "git push $(echo --force) origin main"},
        tool_context=ctx_subst,  # type: ignore[arg-type]
    )
    assert isinstance(res_subst, dict) and res_subst.get("confirmation_required") is True
    assert ctx_subst.request_confirmation.call_args.kwargs["payload"]["proposed_prefixes"] == []

    # 6. Headless binding bypasses prompting cleanly
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            "saas_agent.sandbox.manager.get_current_sandbox_runtime",
            lambda: SimpleNamespace(headless=True),
        )
        ctx_headless = SimpleNamespace(state=state, tool_confirmation=None, request_confirmation=MagicMock())
        assert (
            await plugin.before_tool_callback(
                tool=tool,  # type: ignore[arg-type]
                tool_args={"command": "git push --force origin main"},
                tool_context=ctx_headless,  # type: ignore[arg-type]
            )
            is None
        )
        ctx_headless.request_confirmation.assert_not_called()


@pytest.mark.asyncio
async def test_ask_parent_resurface_resume_and_graceful_degradation() -> None:
    assert "ask_parent" in BUILTIN_TOOL_REGISTRY
    assert "ask_parent" in _HITL_RESURFACEABLE_TOOLS
    assert "ask_parent" in DEFAULT_PROTECTED_TOOL_SUBSTRINGS

    # Empty question fails cleanly
    empty_res = await ask_parent("   ", SimpleNamespace(tool_confirmation=None))  # type: ignore[arg-type]
    assert empty_res["success"] is False

    # Foreground subagent with allow_hitl_resurface=True and spare budget escalates
    coord_ok = SimpleNamespace(
        policy=SimpleNamespace(allow_hitl_resurface=True),
        _hitl_resurfaced_count=0,
    )
    req_mock = MagicMock()
    tok = _ACTIVE_SUBAGENT_CONTEXT.set(
        _ActiveSubagentContext(coordinator=coord_ok, is_background=False, agent_name="worker")  # type: ignore[arg-type]
    )
    try:
        res = await ask_parent(
            "Should I drop legacy columns?",
            SimpleNamespace(tool_confirmation=None, request_confirmation=req_mock),  # type: ignore[arg-type]
        )
        assert res["status"] == "awaiting_parent"
        req_mock.assert_called_once()
        assert req_mock.call_args.kwargs["payload"]["kind"] == "ask_parent"

        # Resumed with parent answer
        resumed = await ask_parent(
            "Should I drop legacy columns?",
            SimpleNamespace(
                tool_confirmation=SimpleNamespace(
                    confirmed=True, payload={"answer": "Keep them for 30 days"}
                )
            ),  # type: ignore[arg-type]
        )
        assert resumed == {"answer": "Keep them for 30 days"}

        # Declined by parent
        declined = await ask_parent(
            "Should I drop legacy columns?",
            SimpleNamespace(
                tool_confirmation=SimpleNamespace(confirmed=False, payload=None)
            ),  # type: ignore[arg-type]
        )
        assert declined["answer"] is None
        assert "declined" in declined["note"].lower()
    finally:
        _ACTIVE_SUBAGENT_CONTEXT.reset(tok)

    # Graceful degradation cases: background, resurface disabled, budget exhausted, headless
    for coord, is_bg in (
        (SimpleNamespace(policy=SimpleNamespace(allow_hitl_resurface=True), _hitl_resurfaced_count=0), True),
        (SimpleNamespace(policy=SimpleNamespace(allow_hitl_resurface=False), _hitl_resurfaced_count=0), False),
        (SimpleNamespace(policy=SimpleNamespace(allow_hitl_resurface=True), _hitl_resurfaced_count=1), False),
    ):
        req_no = MagicMock()
        t = _ACTIVE_SUBAGENT_CONTEXT.set(
            _ActiveSubagentContext(coordinator=coord, is_background=is_bg, agent_name="sub")  # type: ignore[arg-type]
        )
        try:
            out = await ask_parent(
                "Pick option A or B?",
                SimpleNamespace(tool_confirmation=None, request_confirmation=req_no),  # type: ignore[arg-type]
            )
            assert out["answer"] is None and "note" in out
            req_no.assert_not_called()
        finally:
            _ACTIVE_SUBAGENT_CONTEXT.reset(t)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            "saas_agent.sandbox.manager.get_current_sandbox_runtime",
            lambda: SimpleNamespace(headless=True),
        )
        req_hl = MagicMock()
        out_hl = await ask_parent(
            "Approve?",
            SimpleNamespace(tool_confirmation=None, request_confirmation=req_hl),  # type: ignore[arg-type]
        )
        assert out_hl["answer"] is None and "note" in out_hl
        req_hl.assert_not_called()


@pytest.mark.asyncio
async def test_signed_url_redaction_plugin_copy_on_write_and_registry() -> None:
    s3_url = "https://bucket.s3.amazonaws.com/out.png?X-Amz-Algorithm=AWS4&X-Amz-Signature=deadbeef"
    gcs_url = "https://storage.googleapis.com/b/f.pdf?GoogleAccessId=a@b&X-Goog-Signature=cafebabe"
    media_url = "/v1/media/tasks/123/download?exp=9999&sig=abc123"
    public_url = "https://docs.example.com/guide/intro"

    assert is_signed_download_url(s3_url) is True
    assert is_signed_download_url(gcs_url) is True
    assert is_signed_download_url(media_url) is True
    assert is_signed_download_url(public_url) is False

    orig_response = {
        "media_url": s3_url,
        "items": [{"download_url": gcs_url}, {"url": public_url}],
        "relative": media_url,
    }
    orig_content = types.Content(
        role="user",
        parts=[
            types.Part(
                function_response=types.FunctionResponse(
                    name="generate_image",
                    response=orig_response,
                )
            )
        ],
    )
    req = LlmRequest(model="gpt-4o", contents=[orig_content])

    plugin = SignedUrlRedactionPlugin()
    await plugin.before_model_callback(
        callback_context=SimpleNamespace(state={}),  # type: ignore[arg-type]
        llm_request=req,
    )

    new_resp = req.contents[0].parts[0].function_response.response
    assert new_resp["media_url"] == REDACTED_SIGNED_URL_PLACEHOLDER
    assert new_resp["items"][0]["download_url"] == REDACTED_SIGNED_URL_PLACEHOLDER
    assert new_resp["items"][1]["url"] == public_url
    assert new_resp["relative"] == REDACTED_SIGNED_URL_PLACEHOLDER

    # Original persisted payload untouched (copy-on-write)
    assert orig_response["media_url"] == s3_url
    assert orig_response["items"][0]["download_url"] == gcs_url
    assert orig_response["relative"] == media_url

    # Second pass finds nothing to redact
    assert redact_signed_urls_in_request(req) == 0

    # Registered in PLUGIN_FACTORY_REGISTRY
    assert isinstance(build_plugin_from_spec("sandbox_permission"), SandboxPermissionPlugin)
    assert isinstance(build_plugin_from_spec("signed_url_redaction"), SignedUrlRedactionPlugin)
    resolved = resolve_plugins(["sandbox_permission", "signed_url_redaction"])
    assert any(isinstance(p, SandboxPermissionPlugin) for p in resolved)
    assert any(isinstance(p, SignedUrlRedactionPlugin) for p in resolved)
