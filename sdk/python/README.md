# `saas-agent-sdk` (Python)

Official typed async Python SDK for Universal AI Agent Server with full parity across REST, AG-UI 1.0 SSE streaming, A2UI surfaces, resilient checkpoints, single-flight token rotation, and WebSocket / Live BIDI audio.

See [INTEGRATION.md](INTEGRATION.md) for end-to-end examples.

## Quick Start

```python
from saas_agent_sdk import SaasAgentAsyncClient, SQLiteRunCheckpointStore

async with SaasAgentAsyncClient(
    "https://agent.example.com",
    token=access_token,
    checkpoint_store=SQLiteRunCheckpointStore("runs.db"),
) as client:
    conv = await client.conversations.create(agent_id=agent_id, title="Session")
    frames = client.runs.send_message_and_stream(
        conv["id"],
        message="Hello!",
        file_ids=[],
    )
    async for ui_state in client.runs.observe_ui_state(frames):
        if ui_state.messages:
            print(ui_state.messages[-1].text)
```

## Testing

```bash
pytest sdk/python/tests -v
```
