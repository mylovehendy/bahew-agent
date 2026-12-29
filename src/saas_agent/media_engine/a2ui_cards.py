"""A2UI v0.9/1.0 card builders for image generation, LRO video progress, and video playback."""

from __future__ import annotations

import json
from typing import Any, Optional

from saas_agent.agent_runtime.a2ui_service import (
    SAAS_UNIVERSAL_CATALOG_ID_V09,
    SAAS_UNIVERSAL_CATALOG_ID_V10,
    get_builtin_catalog,
    validate_a2ui_operations,
)


def _catalog_id_for(protocol_version: str) -> str:
    return (
        SAAS_UNIVERSAL_CATALOG_ID_V10
        if protocol_version.strip() in ("1.0", "v1.0", "v1")
        else SAAS_UNIVERSAL_CATALOG_ID_V09
    )


def _version_tag(protocol_version: str) -> str:
    return "1.0" if protocol_version.strip() in ("1.0", "v1.0", "v1") else "v0.9"


def _validate_or_raise(ops: list[dict[str, Any]], protocol_version: str) -> list[dict[str, Any]]:
    catalog = get_builtin_catalog("universal", protocol_version)
    res = validate_a2ui_operations(ops, catalogs=[catalog])
    if not res["valid"]:
        raise ValueError(f"Generated A2UI media card failed schema validation: {res['errors']}")
    return ops


def build_image_result_card(
    *,
    surface_id: str,
    image_url: str,
    prompt: str,
    model_key: str,
    size: str,
    credits_charged: int,
    filename: str,
    version: int,
    conversation_id: Optional[str] = None,
    protocol_version: str = "1.0",
) -> list[dict[str, Any]]:
    """Build a cross-platform A2UI card for a generated image with lightweight REST action buttons."""
    ver = _version_tag(protocol_version)
    cat_id = _catalog_id_for(protocol_version)
    short_prompt = prompt if len(prompt) <= 120 else f"{prompt[:117]}..."

    components: list[dict[str, Any]] = [
        {"id": "root", "component": "Card", "child": "card_col"},
        {
            "id": "card_col",
            "component": "Column",
            "children": ["img_preview", "meta_row", "prompt_txt", "action_row"],
        },
        {
            "id": "img_preview",
            "component": "Image",
            "url": image_url,
            "description": short_prompt,
            "fit": "contain",
            "variant": "largeFeature",
        },
        {
            "id": "meta_row",
            "component": "Row",
            "children": ["model_badge", "meta_txt"],
        },
        {
            "id": "model_badge",
            "component": "Badge",
            "text": model_key,
            "variant": "primary",
        },
        {
            "id": "meta_txt",
            "component": "Text",
            "text": f"{size} · {filename} (v{version}) · 消耗 {credits_charged} 积分",
            "variant": "caption",
        },
        {
            "id": "prompt_txt",
            "component": "Text",
            "text": short_prompt,
            "variant": "body",
        },
        {
            "id": "action_row",
            "component": "Row",
            "children": ["btn_to_video", "btn_regen", "btn_download"],
        },
        {
            "id": "btn_to_video",
            "component": "Button",
            "child": "btn_to_video_txt",
            "variant": "primary",
            "action": {
                "event": {
                    "name": "media.image_to_video",
                    "context": {
                        "mode": "rest",
                        "method": "POST",
                        "endpoint": "/v1/media/videos/generate",
                        "bodyJson": json.dumps(
                            {
                                k: v
                                for k, v in {
                                    "prompt": prompt,
                                    "first_frame_artifact": filename,
                                    "first_frame_version": version,
                                    "conversation_id": conversation_id,
                                    "duration": 5,
                                    "resolution": "768P",
                                }.items()
                                if v is not None
                            },
                            ensure_ascii=False,
                        ),
                    },
                }
            },
        },
        {"id": "btn_to_video_txt", "component": "Text", "text": "以此图生成视频"},
        {
            "id": "btn_regen",
            "component": "Button",
            "child": "btn_regen_txt",
            "action": {
                "event": {
                    "name": "media.regenerate_image",
                    "context": {
                        "mode": "rest",
                        "method": "POST",
                        "endpoint": "/v1/media/images/generate",
                        "bodyJson": json.dumps(
                            {
                                k: v
                                for k, v in {
                                    "prompt": prompt,
                                    "model": model_key,
                                    "size": size,
                                    "n": 1,
                                    "conversation_id": conversation_id,
                                }.items()
                                if v is not None
                            },
                            ensure_ascii=False,
                        ),
                    },
                }
            },
        },
        {"id": "btn_regen_txt", "component": "Text", "text": "再来一张"},
        {
            "id": "btn_download",
            "component": "Button",
            "child": "btn_download_txt",
            "action": {
                "event": {
                    "name": "media.download",
                    "context": {
                        "mode": "download",
                        "url": f"{image_url}{'&' if '?' in image_url else '?'}download=1",
                        "filename": filename,
                    },
                }
            },
        },
        {"id": "btn_download_txt", "component": "Text", "text": "下载原图"},
    ]

    ops = [
        {"version": ver, "createSurface": {"surfaceId": surface_id, "catalogId": cat_id}},
        {"version": ver, "updateComponents": {"surfaceId": surface_id, "components": components}},
    ]
    return _validate_or_raise(ops, protocol_version)


def build_video_progress_card(
    *,
    surface_id: str,
    task_id: str,
    model_key: str,
    resolution: str,
    duration: int,
    progress: int,
    reserved_credits: int,
    status_label: str = "视频生成中",
    protocol_version: str = "1.0",
) -> list[dict[str, Any]]:
    """Build an A2UI progress card for an async LRO video generation task."""
    ver = _version_tag(protocol_version)
    cat_id = _catalog_id_for(protocol_version)
    components: list[dict[str, Any]] = [
        {"id": "root", "component": "Card", "child": "card_col"},
        {
            "id": "card_col",
            "component": "Column",
            "children": ["hdr_row", "prog_bar", "action_row"],
        },
        {
            "id": "hdr_row",
            "component": "Row",
            "children": ["status_badge", "hdr_txt"],
        },
        {
            "id": "status_badge",
            "component": "Badge",
            "text": status_label,
            "variant": "info",
        },
        {
            "id": "hdr_txt",
            "component": "Text",
            "text": f"{model_key} · {resolution} · {duration}s · 预扣 {reserved_credits} 积分",
            "variant": "caption",
        },
        {
            "id": "prog_bar",
            "component": "ProgressBar",
            "label": f"任务 {task_id[:8]}...",
            "value": max(0, min(100, int(progress))),
            "max": 100,
            "showPercent": True,
            "status": "default",
        },
        {
            "id": "action_row",
            "component": "Row",
            "children": ["btn_refresh", "btn_cancel"],
        },
        {
            "id": "btn_refresh",
            "component": "Button",
            "child": "btn_refresh_txt",
            "variant": "primary",
            "action": {
                "event": {
                    "name": "media.refresh_video_task",
                    "context": {
                        "mode": "rest",
                        "method": "GET",
                        "endpoint": f"/v1/media/tasks/{task_id}",
                    },
                }
            },
        },
        {"id": "btn_refresh_txt", "component": "Text", "text": "刷新进度"},
        {
            "id": "btn_cancel",
            "component": "Button",
            "child": "btn_cancel_txt",
            "action": {
                "event": {
                    "name": "media.cancel_video_task",
                    "context": {
                        "mode": "rest",
                        "method": "POST",
                        "endpoint": f"/v1/media/tasks/{task_id}/cancel",
                    },
                }
            },
        },
        {"id": "btn_cancel_txt", "component": "Text", "text": "取消并退积分"},
    ]
    ops = [
        {"version": ver, "createSurface": {"surfaceId": surface_id, "catalogId": cat_id}},
        {"version": ver, "updateComponents": {"surfaceId": surface_id, "components": components}},
    ]
    return _validate_or_raise(ops, protocol_version)


def build_video_completed_card(
    *,
    surface_id: str,
    task_id: str,
    video_url: str,
    prompt: str,
    model_key: str,
    resolution: str,
    duration: int,
    credits_charged: int,
    filename: str,
    version: int,
    conversation_id: Optional[str] = None,
    protocol_version: str = "1.0",
) -> list[dict[str, Any]]:
    """Build an A2UI Video preview card when async LRO video generation completes."""
    ver = _version_tag(protocol_version)
    cat_id = _catalog_id_for(protocol_version)
    short_prompt = prompt if len(prompt) <= 120 else f"{prompt[:117]}..."
    components: list[dict[str, Any]] = [
        {"id": "root", "component": "Card", "child": "card_col"},
        {
            "id": "card_col",
            "component": "Column",
            "children": ["video_player", "meta_row", "prompt_txt", "action_row"],
        },
        {
            "id": "video_player",
            "component": "Video",
            "url": video_url,
        },
        {
            "id": "meta_row",
            "component": "Row",
            "children": ["status_badge", "meta_txt"],
        },
        {
            "id": "status_badge",
            "component": "Badge",
            "text": "已完成",
            "variant": "success",
        },
        {
            "id": "meta_txt",
            "component": "Text",
            "text": f"{model_key} · {resolution} · {duration}s · {filename} (v{version}) · 消耗 {credits_charged} 积分",
            "variant": "caption",
        },
        {
            "id": "prompt_txt",
            "component": "Text",
            "text": short_prompt,
            "variant": "body",
        },
        {
            "id": "action_row",
            "component": "Row",
            "children": ["btn_download", "btn_regen"],
        },
        {
            "id": "btn_download",
            "component": "Button",
            "child": "btn_download_txt",
            "variant": "primary",
            "action": {
                "event": {
                    "name": "media.download",
                    "context": {
                        "mode": "download",
                        "url": f"{video_url}{'&' if '?' in video_url else '?'}download=1",
                        "filename": filename,
                    },
                }
            },
        },
        {"id": "btn_download_txt", "component": "Text", "text": "下载 MP4"},
        {
            "id": "btn_regen",
            "component": "Button",
            "child": "btn_regen_txt",
            "action": {
                "event": {
                    "name": "media.regenerate_video",
                    "context": {
                        "mode": "rest",
                        "method": "POST",
                        "endpoint": "/v1/media/videos/generate",
                        "bodyJson": json.dumps(
                            {
                                k: v
                                for k, v in {
                                    "prompt": prompt,
                                    "model": model_key,
                                    "resolution": resolution,
                                    "duration": duration,
                                    "conversation_id": conversation_id,
                                }.items()
                                if v is not None
                            },
                            ensure_ascii=False,
                        ),
                    },
                }
            },
        },
        {"id": "btn_regen_txt", "component": "Text", "text": "再生成一版"},
    ]
    ops = [
        {"version": ver, "createSurface": {"surfaceId": surface_id, "catalogId": cat_id}},
        {"version": ver, "updateComponents": {"surfaceId": surface_id, "components": components}},
    ]
    return _validate_or_raise(ops, protocol_version)


def build_video_failed_card(
    *,
    surface_id: str,
    task_id: str,
    model_key: str,
    error_message: str,
    refunded_credits: int,
    status_label: str = "生成失败",
    protocol_version: str = "1.0",
) -> list[dict[str, Any]]:
    """Build an A2UI error/refund status card for failed or cancelled video tasks."""
    ver = _version_tag(protocol_version)
    cat_id = _catalog_id_for(protocol_version)
    components: list[dict[str, Any]] = [
        {"id": "root", "component": "Card", "child": "card_col"},
        {
            "id": "card_col",
            "component": "Column",
            "children": ["hdr_row", "err_txt"],
        },
        {
            "id": "hdr_row",
            "component": "Row",
            "children": ["status_badge", "hdr_txt"],
        },
        {
            "id": "status_badge",
            "component": "Badge",
            "text": status_label,
            "variant": "danger",
        },
        {
            "id": "hdr_txt",
            "component": "Text",
            "text": f"{model_key} · 任务 {task_id[:8]}... · 已退还 {refunded_credits} 积分",
            "variant": "caption",
        },
        {
            "id": "err_txt",
            "component": "Text",
            "text": error_message or "视频生成失败，已原路退还预扣积分。",
            "variant": "body",
        },
    ]
    ops = [
        {"version": ver, "createSurface": {"surfaceId": surface_id, "catalogId": cat_id}},
        {"version": ver, "updateComponents": {"surfaceId": surface_id, "components": components}},
    ]
    return _validate_or_raise(ops, protocol_version)
