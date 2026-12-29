"""Tests for inline text & document attachment normalization across ADK model adapters."""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import Any
import zipfile

from google.adk.models.llm_request import LlmRequest
from google.genai import types
import pytest

from saas_agent.agent_runtime.model_router import (
    _get_saas_openai_llm_cls,
    prepare_llm_request_inline_attachments,
)
from saas_agent.agent_runtime.openai_responses_adapter import SaasOpenAIResponsesLlm
from saas_agent.agent_runtime.plugins import AguiProtocolBridgePlugin, SubagentEventTracker


def _make_minimal_docx_bytes(paragraph_text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "word/document.xml",
            (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                f"<w:body><w:p><w:r><w:t>{paragraph_text}</w:t></w:r></w:p></w:body>"
                "</w:document>"
            ),
        )
    return buf.getvalue()


def test_prepare_llm_request_inline_attachments_decodes_text_json_svg_and_docx_immutably() -> None:
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    docx_bytes = _make_minimal_docx_bytes("Hello from DOCX attachment")

    original_parts = [
        types.Part.from_text(text="这是什么呢"),
        types.Part(
            inline_data=types.Blob(
                mime_type="text/plain",
                data="appName=DemoJournal\nversion=1.0.1".encode("utf-8"),
                display_name="appInfo.txt",
            )
        ),
        types.Part(
            inline_data=types.Blob(
                mime_type="application/json",
                data=b'{"feature":"companion"}',
                display_name="meta.json",
            )
        ),
        types.Part(
            inline_data=types.Blob(
                mime_type="image/svg+xml",
                data=b"<svg><circle/></svg>",
                display_name="icon.svg",
            )
        ),
        types.Part(
            inline_data=types.Blob(
                mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                data=docx_bytes,
                display_name="notes.docx",
            )
        ),
        types.Part(
            inline_data=types.Blob(
                mime_type="image/png",
                data=png_bytes,
                display_name="photo.png",
            )
        ),
    ]
    original_content = types.Content(role="user", parts=list(original_parts))
    req = LlmRequest(model="gpt-5", contents=[original_content])

    prepared = prepare_llm_request_inline_attachments(req)
    assert prepared is not req
    # Original Content & parts remain untouched so ADK session history preserves blobs.
    assert len(original_content.parts) == 6
    assert original_content.parts[1].inline_data is not None

    out_parts = prepared.contents[0].parts
    assert len(out_parts) == 6
    assert out_parts[0].text == "这是什么呢"
    assert "[Attached file: appInfo.txt (text/plain)]" in (out_parts[1].text or "")
    assert "appName=DemoJournal" in (out_parts[1].text or "")
    assert "[Attached file: meta.json (application/json)]" in (out_parts[2].text or "")
    assert '{"feature":"companion"}' in (out_parts[2].text or "")
    assert "[Attached file: icon.svg (image/svg+xml)]" in (out_parts[3].text or "")
    assert "<svg><circle/></svg>" in (out_parts[3].text or "")
    assert "[Attached file: notes.docx" in (out_parts[4].text or "")
    assert "Hello from DOCX attachment" in (out_parts[4].text or "")
    assert out_parts[5].inline_data is not None
    assert out_parts[5].inline_data.mime_type == "image/png"


@pytest.mark.asyncio
async def test_saas_openai_llm_converts_text_pdf_and_binary_attachments_without_image_url() -> None:
    captured_kwargs: list[dict[str, Any]] = []

    async def _fake_create(**kwargs: Any) -> Any:
        captured_kwargs.append(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="收到了 appInfo.txt 的内容。", tool_calls=None),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=8, total_tokens=18),
        )

    SaasOpenAILlm = _get_saas_openai_llm_cls()
    llm = SaasOpenAILlm(model="gpt-4o", api_key="sk-test")
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_fake_create))
    )
    llm.__dict__["_openai_client"] = fake_client

    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    req = LlmRequest(
        model="gpt-4o",
        contents=[
            types.Content(
                role="user",
                parts=[
                    types.Part.from_text(text="这是什么呢"),
                    types.Part(
                        inline_data=types.Blob(
                            mime_type="text/plain",
                            data=b"DemoJournal appInfo secret line",
                            display_name="appInfo.txt",
                        )
                    ),
                    types.Part(
                        inline_data=types.Blob(
                            mime_type="application/pdf",
                            data=b"%PDF-1.4\n",
                            display_name="scan.pdf",
                        )
                    ),
                    types.Part(
                        inline_data=types.Blob(
                            mime_type="application/zip",
                            data=b"PK\x03\x04",
                            display_name="archive.zip",
                        )
                    ),
                    types.Part(
                        inline_data=types.Blob(
                            mime_type="image/png",
                            data=png_bytes,
                            display_name="shot.png",
                        )
                    ),
                ],
            )
        ],
    )

    responses = [r async for r in llm.generate_content_async(req, stream=False)]
    assert len(responses) == 1
    assert len(captured_kwargs) == 1

    sent_messages = captured_kwargs[0]["messages"]
    user_msg = next(m for m in sent_messages if m["role"] == "user")
    content_parts = user_msg["content"]
    assert isinstance(content_parts, list)

    text_blocks = [p["text"] for p in content_parts if p.get("type") == "text"]
    image_blocks = [p for p in content_parts if p.get("type") == "image_url"]

    assert len(image_blocks) == 1
    assert image_blocks[0]["image_url"]["url"].startswith("data:image/png;base64,")

    combined_text = "\n".join(text_blocks)
    assert "这是什么呢" in combined_text
    assert "DemoJournal appInfo secret line" in combined_text
    assert "[Attached PDF file: scan.pdf" in combined_text
    assert "[Attached file: archive.zip (application/zip, 4 bytes)" in combined_text


def test_saas_openai_responses_llm_maps_text_to_input_text_and_keeps_pdf_and_image() -> None:
    llm = SaasOpenAIResponsesLlm(model="gpt-5", api_key="sk-test")
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"

    req = LlmRequest(
        model="gpt-5",
        contents=[
            types.Content(
                role="user",
                parts=[
                    types.Part.from_text(text="请总结文件"),
                    types.Part(
                        inline_data=types.Blob(
                            mime_type="text/plain",
                            data=b"Hello responses txt",
                            display_name="appInfo.txt",
                        )
                    ),
                    types.Part(
                        inline_data=types.Blob(
                            mime_type="application/pdf",
                            data=b"%PDF-1.4\n",
                            display_name="report.pdf",
                        )
                    ),
                    types.Part(
                        inline_data=types.Blob(
                            mime_type="application/zip",
                            data=b"PK\x03\x04",
                            display_name="bundle.zip",
                        )
                    ),
                    types.Part(
                        inline_data=types.Blob(
                            mime_type="image/png",
                            data=png_bytes,
                            display_name="img.png",
                        )
                    ),
                ],
            )
        ],
    )

    items = llm._get_response_input(req)
    assert len(items) == 1
    parts = items[0]["content"]
    types_list = [p["type"] for p in parts]
    assert types_list == ["input_text", "input_text", "input_file", "input_text", "input_image"]
    assert "Hello responses txt" in parts[1]["text"]
    assert parts[2]["filename"] == "report.pdf"
    assert "[Attached file: bundle.zip" in parts[3]["text"]


@pytest.mark.asyncio
async def test_agui_protocol_bridge_plugin_normalizes_inline_text_without_mutating_original_content() -> None:
    tracker = SubagentEventTracker(root_agent_name="demo_journal_companion")
    plugin = AguiProtocolBridgePlugin(tracker=tracker)

    original_content = types.Content(
        role="user",
        parts=[
            types.Part.from_text(text="这是什么呢"),
            types.Part(
                inline_data=types.Blob(
                    mime_type="text/plain",
                    data=b"Plugin inline text body",
                    display_name="appInfo.txt",
                )
            ),
        ],
    )
    req = LlmRequest(model="gemini-2.5-flash", contents=[original_content])
    callback_ctx = SimpleNamespace(_invocation_context=None)

    res = await plugin.before_model_callback(callback_context=callback_ctx, llm_request=req)
    assert res is None
    assert original_content.parts[1].inline_data is not None
    assert req.contents[0] is not original_content
    assert "Plugin inline text body" in (req.contents[0].parts[1].text or "")
