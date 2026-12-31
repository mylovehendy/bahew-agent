"""Model Provider & Allowed Model Catalog API for App Clients and End Users."""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy import select

from saas_agent.agent_runtime.model_router import (
    normalize_provider_name,
    platform_has_provider_key,
    select_default_model_from_credentials,
)
from saas_agent.api_gateway.auth import PrincipalContext, get_current_principal
from saas_agent.config import Settings
from saas_agent.domain.models import AppCredentialModel

router = APIRouter(prefix="/v1/models", tags=["model catalog"])

_DEFAULT_PROVIDER_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "provider": "gemini",
        "display_name": "Google Gemini (Native)",
        "models": ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.0-flash"],
        "supports_byok": True,
        "supports_live_bidi": True,
    },
    {
        "provider": "gemma",
        "display_name": "Google Gemma (Gemini API)",
        "models": ["gemma-3-27b-it", "gemma-3-12b-it"],
        "supports_byok": True,
        "supports_live_bidi": False,
    },
    {
        "provider": "gemma3_ollama",
        "display_name": "Gemma 3 (Ollama Local)",
        "models": ["gemma3", "gemma3:12b", "gemma3:27b"],
        "supports_byok": True,
        "supports_live_bidi": False,
    },
    {
        "provider": "openai_native",
        "display_name": "OpenAI Chat Completions (Native)",
        "models": ["gpt-4o", "gpt-4o-mini", "gpt-4.1", "o3-mini"],
        "supports_byok": True,
        "supports_live_bidi": False,
    },
    {
        "provider": "openai_responses",
        "display_name": "OpenAI Responses API (Native Tools)",
        "models": ["gpt-4o", "gpt-4.1", "gpt-5", "o3-mini"],
        "supports_byok": True,
        "supports_live_bidi": False,
    },
    {
        "provider": "azure_openai_responses",
        "display_name": "Azure OpenAI Responses API",
        "models": ["gpt-4o", "gpt-4.1", "gpt-5"],
        "supports_byok": True,
        "supports_live_bidi": False,
    },
    {
        "provider": "openai",
        "display_name": "OpenAI (LiteLLM)",
        "models": ["gpt-4o", "gpt-4o-mini", "gpt-4.1"],
        "supports_byok": True,
        "supports_live_bidi": False,
    },
    {
        "provider": "anthropic_native",
        "display_name": "Anthropic Claude (Native)",
        "models": ["claude-sonnet-4-20250514", "claude-3-7-sonnet-latest"],
        "supports_byok": True,
        "supports_live_bidi": False,
    },
    {
        "provider": "anthropic",
        "display_name": "Anthropic Claude (LiteLLM)",
        "models": ["claude-sonnet-4-20250514", "claude-3-5-haiku-latest"],
        "supports_byok": True,
        "supports_live_bidi": False,
    },
    {
        "provider": "deepseek",
        "display_name": "DeepSeek",
        "models": ["deepseek-chat", "deepseek-reasoner"],
        "supports_byok": True,
        "supports_live_bidi": False,
    },
    {
        "provider": "openai_compatible",
        "display_name": "OpenAI-Compatible Custom Endpoint",
        "models": [],
        "supports_byok": True,
        "supports_live_bidi": False,
    },
    {
        "provider": "openai_realtime",
        "display_name": "OpenAI Realtime Voice (WebSocket)",
        "models": ["gpt-realtime", "gpt-4o-realtime-preview"],
        "supports_byok": True,
        "supports_live_bidi": True,
    },
    {
        "provider": "qwen_realtime",
        "display_name": "Alibaba Qwen Omni Realtime (DashScope WebSocket)",
        "models": ["qwen3.8-omni-flash-realtime", "qwen-omni-turbo-realtime"],
        "supports_byok": True,
        "supports_live_bidi": True,
    },
)


class ModelProviderInfo(BaseModel):
    provider: str
    display_name: str
    models: list[str]
    platform_configured: bool
    byok_configured: bool
    byok_allowed_models: list[str]
    supports_byok: bool
    supports_live_bidi: bool


class ModelCatalogResponse(BaseModel):
    default_provider: str
    default_model: str
    providers: list[ModelProviderInfo]





@router.get("", response_model=ModelCatalogResponse)
async def list_available_models(
    request: Request,
    principal: PrincipalContext = Depends(get_current_principal),
) -> ModelCatalogResponse:
    """List supported model providers, defaults, and app-specific BYOK restrictions."""
    settings: Settings = request.app.state.settings
    db_manager = request.app.state.db_manager

    async with db_manager.session(app_id=principal.app_id) as db_session:
        creds = (
            await db_session.scalars(
                select(AppCredentialModel)
                .where(
                    AppCredentialModel.app_id == principal.app_id,
                    AppCredentialModel.is_active.is_(True),
                )
                .order_by(
                    AppCredentialModel.priority.asc(),
                    AppCredentialModel.updated_at.desc(),
                    AppCredentialModel.created_at.desc(),
                )
            )
        ).all()

    byok_by_provider: dict[str, list[AppCredentialModel]] = {}
    for c in creds:
        byok_by_provider.setdefault(normalize_provider_name(c.provider), []).append(c)

    def _merge_allowed_models(cred_list: list[AppCredentialModel]) -> list[str]:
        if not cred_list:
            return []
        merged: list[str] = []
        seen: set[str] = set()
        for c in cred_list:
            c_allowed = [str(m).strip() for m in (c.allowed_models or []) if str(m).strip()]
            if not c_allowed:
                return []
            for m in c_allowed:
                if m not in seen:
                    seen.add(m)
                    merged.append(m)
        return merged

    known_providers: set[str] = set()
    providers: list[ModelProviderInfo] = []
    for entry in _DEFAULT_PROVIDER_CATALOG:
        p_name = entry["provider"]
        known_providers.add(p_name)
        cred_list = list(byok_by_provider.get(p_name) or [])
        if not cred_list and p_name in (
            "openai_native",
            "openai_responses",
            "azure_openai_responses",
            "openai_compatible",
        ):
            cred_list = list(byok_by_provider.get("openai") or [])
        if not cred_list and p_name == "anthropic_native":
            cred_list = list(byok_by_provider.get("anthropic") or [])
        allowed = _merge_allowed_models(cred_list)
        models = allowed if allowed else list(entry["models"])
        providers.append(
            ModelProviderInfo(
                provider=p_name,
                display_name=entry["display_name"],
                models=models,
                platform_configured=platform_has_provider_key(p_name, settings),
                byok_configured=bool(cred_list),
                byok_allowed_models=allowed,
                supports_byok=entry["supports_byok"],
                supports_live_bidi=entry["supports_live_bidi"],
            )
        )

    for p_name, cred_list in byok_by_provider.items():
        if p_name in known_providers:
            continue
        allowed = _merge_allowed_models(cred_list)
        providers.append(
            ModelProviderInfo(
                provider=p_name,
                display_name=f"Custom Gateway ({p_name})",
                models=allowed,
                platform_configured=False,
                byok_configured=True,
                byok_allowed_models=allowed,
                supports_byok=True,
                supports_live_bidi=False,
            )
        )

    default_provider, default_model = select_default_model_from_credentials(
        creds,
        settings=settings,
    )
    return ModelCatalogResponse(
        default_provider=default_provider,
        default_model=default_model,
        providers=providers,
    )
