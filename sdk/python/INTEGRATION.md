# Python SDK Integration Guide (`saas-agent-sdk`)

## Installation

```bash
pip install -e sdk/python
# Optional dev/test dependencies
pip install -e "sdk/python[dev]"
```

## 1. Server-Side Token Exchange (Never expose `sk-app-*` to end-user devices)

```python
async with SaasAgentAsyncClient("https://agent.example.com", token=app_api_key) as backend:
    exchanged = await backend.apps.exchange_user_token(
        external_sub="user-12345",
        display_name="Alice",
        create_if_missing=True,
    )
    # Return exchanged["access_token"], exchanged["refresh_token"] to the client
```

## 2. Single-Flight Rotating Session

```python
from saas_agent_sdk import SaasAgentAsyncClient, TokenSession

async with SaasAgentAsyncClient("https://agent.example.com") as client:
    await client.set_token_session(
        TokenSession(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_in=3600,
        )
    )
    # Concurrent 401 responses share one POST /v1/auth/refresh call.
    profile = await client.users.get_my_profile()
    credits = await client.users.get_my_credits()
```

## 3. Decoupled Runs, Reconnection, Cancel & HITL Resume

```python
from saas_agent_sdk import RunPhase, SQLiteRunCheckpointStore

store = SQLiteRunCheckpointStore("./checkpoints.db")
async with SaasAgentAsyncClient(base_url, token=jwt, checkpoint_store=store) as client:
    frames = client.runs.send_message_and_stream(
        conv_id,
        message="Generate a quarterly summary",
        file_ids=[file_id],
        auto_resume_on_crash=True,
    )
    async for state in client.runs.observe_ui_state(frames):
        if state.phase == RunPhase.INTERRUPTED and state.is_awaiting_human_approval:
            async for resumed in client.runs.resume_and_stream(
                state.run_id, confirmed=True, payload={"note": "approved"}
            ):
                print(resumed.event)
```

## 4. Namespaced Resource APIs

- `client.auth`: `refresh`, `logout`, `create_ws_ticket`
- `client.users`: `get_my_profile`, `update_my_profile`, `issue_my_token`, `get_my_usage_summary`, `list_my_usage_records`, `get_my_credits`, `get_my_credit_ledger`
- `client.apps`: `get_my_app`, `list_bound_agents`, `list_models`, `get_agent_capabilities`, `get_agent_catalog`, `list_agent_presets`, `export_blueprint`, `apply_blueprint`, `list_a2ui_catalogs`, `get_a2ui_catalog`, `trigger_agent`, plus `create_user`, `list_users`, `exchange_user_token`, `create_api_key`, `rotate_api_key`, `topup_user_credits` (supports `reference_id` / `deduct_from_app_wallet`), etc.
- `client.agents`: `list`, `get`, `create`, `update`, `delete`, `publish`, `list_versions`, `list_presets`, `get_catalog`, `get_capabilities`, `evaluate`, `optimize`
- `client.conversations`: `create`, `list`, `get`, `update`, `delete`, `get_messages`, `get_state`, `rotate_session`, `rewind`, `list_adk_sessions`, `save_artifact`, `list_artifacts`, `list_artifact_versions`, `get_artifact`, `delete_artifact`
- `client.runs`: `create`, `list`, `get`, `get_events_history`, `get_steps`, `cancel`, `resume`, `stream_events_raw`, `send_message_and_stream`, `stream_with_reconnect`, `follow_run_chain`, `resume_and_stream` (supports `status`), `observe_ui_state`, `reconcile_pending`
- `client.files`: `upload`, `list` (supports `user_id`), `get_metadata`, `download_bytes`, `delete`
- `client.media`: `list_models`, `generate_images`, `generate_video`, `get_task`, `cancel_task`
- `client.memories`: `upsert`, `list`, `search`, `merge`, `update`, `delete`, `get_profile`, `update_profile`, `run_dream_review`
- `client.knowledge`: `create`, `list`, `get`, `update`, `delete`, `reindex`, `ingest_document`, `list_documents`, `get_document`, `update_document`, `reindex_document`, `delete_document`, `search`, `search_multi`, `list_document_chunks`
- `client.routines`: `create`, `list`, `get`, `update`, `delete`, `trigger_now`
- `client.tools`: `create`, `list` (supports `kind` / `is_enabled`), `get`, `update`, `delete`, `list_builtin_skills`, `get_builtin_skill`, `parse_skill_zip`, `upload_skill_zip`, `discover_mcp`, `preview_openapi`
- `client.sandboxes`: `list` (supports `offset`), `get`, `renew`, `delete`, `list_audit_logs` (supports `offset`)
- `client.webhooks`: `create`, `list`, `get`, `update`, `delete`, `list_deliveries` (supports `offset`), `test`
- `client.user_credentials`: `list`, `upsert`, `delete` (URL-encoded `credential_key`)

### Developer Wallet, Auth Config & 402 Error Triage

Control-plane helper methods on `SaasAgentAsyncClient`:
- `get_platform_auth_config()`, `register_platform_user(..., turnstile_token=...)`
- `create_app(..., max_concurrent_runs=..., monthly_budget_micros=..., initial_balance_micros=..., enforce_balance=...)`
- `update_wallet(enforce_balance=...)`, `list_wallet_ledger(limit=..., offset=...)`
- `get_developer_wallet()`, `list_developer_wallet_ledger(limit=..., offset=...)`
- `topup_developer_wallet(user_id, amount_micros=..., description=...)`, `update_developer_wallet(user_id, enforce_balance=...)`
- `list_billing_plans()`, `update_global_plan(slug, payload)`
- `get_subscription()`, `subscribe_plan(plan_slug=..., enforce_balance=...)`
- `get_developer_subscription()`, `subscribe_developer_plan(plan_slug=..., enforce_balance=...)`, `get_developer_usage_quotas()`
- `get_payment_providers()`, `create_payment_order(...)`, `list_payment_orders(limit=..., offset=...)`, `get_payment_order(order_no, sync=...)`

For `402`/`403` errors, inspect `SaasAgentApiError`:
- `err.is_user_credits_insufficient` (`USER_CREDITS_INSUFFICIENT`): end-user media credit balance is low — prompt top-up / reward flow.
- `err.is_app_billing_error` (`APP_WALLET_EXHAUSTED`, `DEVELOPER_WALLET_EXHAUSTED`, `APP_BUDGET_EXCEEDED`, `TRIAL_MODEL_RESTRICTED`, `TRIAL_MEDIA_RESTRICTED`): app/developer wallet (including platform-managed E2B sandbox balance checks), trial restriction, or monthly budget — configure BYOK (LLM / Media / E2B Sandbox) or top up the developer/app wallet.
- `err.is_plan_feature_disabled` (`PLAN_FEATURE_DISABLED`, `403` / `ApiErrorKind.PERMISSION_DENIED`): requested feature is disabled by the resolved billing plan — prompt plan upgrade instead of retrying.

## 5. WebSocket & Live BIDI Voice

```python
ws = client.open_websocket(conv_id)
await ws.connect()  # Uses POST /v1/auth/ws-ticket + Sec-WebSocket-Protocol
await ws.live_start(audio_transport="binary")
await ws.live_input_binary_pcm(live_id, pcm_bytes, sample_rate_hz=16_000)
```
Use `LiveVoiceSessionController` to bind any `LiveAudioEngine` implementation with automatic barge-in flush, captions (`append`/`replace`), and session resumption handles.
It also tracks `last_turn_complete_reason` (from `adk_live_turn_complete`), `last_usage` (from `adk_live_usage`), and ephemeral `last_video_frame` (from `adk_live_video`).
In standard streaming runs, `AguiEventReducer` folds `adk_tool_display_names` into `RunUiState.tool_display_names` and `ToolCallState.display_name`, and folds `provider_native_tool_progress` / `provider_native_tool_result` (excluding `annotation` progress events) into `RunUiState.provider_native_tools` (`list[ProviderNativeToolState]`). Real-time native-tool lifecycle updates are also bridged to `ACTIVITY_SNAPSHOT(activity_type="PROGRESS")` with `content["phase"] == "provider_native_tool"` (available via `RunUiState.progress_activities`).
