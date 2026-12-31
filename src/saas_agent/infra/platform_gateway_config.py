"""Dynamic DB-backed platform built-in gateway configuration service.

Precedence:
    PostgreSQL `platform_gateway_settings` row > system default (no `.env` dependency).

Secrets (`secret_str`, `secret_str_list`) are encrypted at rest with Fernet via
`CredentialVault` and never returned in plaintext by `get_snapshot()`.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
import json
import logging
import re
from typing import Any, Literal, Optional
import uuid

from sqlalchemy import delete, select

from saas_agent.agent_runtime.mcp_skills import async_validate_remote_url
from saas_agent.config import (
    PLATFORM_GATEWAY_MANAGED_KEYS,
    Settings,
)
from saas_agent.domain.crypto import CredentialVault
from saas_agent.domain.exceptions import DomainError
from saas_agent.domain.models import (
    MediaGatewayBindingModel,
    PlatformGatewaySettingModel,
    utcnow,
)
from saas_agent.infra.database import DatabaseManager
from saas_agent.infra.redis_client import RedisManager

logger = logging.getLogger(__name__)

SettingCategory = Literal["llm", "media", "embedding", "speech_sandbox", "payment"]
SettingValueType = Literal[
    "str",
    "optional_str",
    "url",
    "bool",
    "secret_str",
    "secret_str_list",
    "gateway_endpoint_list",
    "int",
    "float",
]


@dataclass(frozen=True)
class GatewaySettingCategoryMeta:
    key: SettingCategory
    label: str
    description: str


@dataclass(frozen=True)
class GatewaySettingFieldSpec:
    key: str
    category: SettingCategory
    value_type: SettingValueType
    label: str
    description: str
    required: bool = False
    empty_value: Any = None
    allowed_values: Optional[tuple[str, ...]] = None
    min_value: Optional[float] = None
    max_value: Optional[float] = None

    @property
    def is_secret(self) -> bool:
        return self.value_type in ("secret_str", "secret_str_list", "gateway_endpoint_list")


PLATFORM_GATEWAY_CATEGORIES: tuple[GatewaySettingCategoryMeta, ...] = (
    GatewaySettingCategoryMeta(
        key="llm",
        label="语言模型网关",
        description="配置平台默认模型、推理参数与 OpenAI / Gemini / Anthropic / DeepSeek 网关地址及密钥。",
    ),
    GatewaySettingCategoryMeta(
        key="media",
        label="媒体生成网关",
        description="配置平台图片与视频生成网关地址、密钥、默认模型、轮询/超时与 APIMart Webhook 参数。",
    ),
    GatewaySettingCategoryMeta(
        key="embedding",
        label="向量嵌入网关",
        description="配置长期记忆与知识库 RAG 的默认 Embedding 服务提供商、模型与密钥。",
    ),
    GatewaySettingCategoryMeta(
        key="speech_sandbox",
        label="实时语音与沙箱",
        description="配置 DashScope / ElevenLabs 实时语音以及 E2B 沙箱执行环境的平台级密钥。",
    ),
    GatewaySettingCategoryMeta(
        key="payment",
        label="支付网关",
        description="配置支付宝（RSA2）、微信支付 v3（Native 扫码）、Stripe 与 USD/CNY 汇率及订单过期时间（密钥加密存储）。",
    ),
)

PLATFORM_GATEWAY_FIELDS: tuple[GatewaySettingFieldSpec, ...] = (
    # --- LLM Gateways (17) ---
    GatewaySettingFieldSpec(
        key="default_model_provider",
        category="llm",
        value_type="str",
        label="默认模型 Provider",
        description="未配置应用级 BYOK 时默认使用的模型协议提供商。",
        required=True,
    ),
    GatewaySettingFieldSpec(
        key="default_model_name",
        category="llm",
        value_type="str",
        label="默认模型名称",
        description="未配置应用级 BYOK 时默认调用的模型 ID。",
        required=True,
    ),
    GatewaySettingFieldSpec(
        key="default_reasoning_effort",
        category="llm",
        value_type="optional_str",
        label="默认推理强度",
        description="推理模型未显式指定时的默认 reasoning effort。",
        allowed_values=("none", "minimal", "low", "medium", "high", "xhigh"),
    ),
    GatewaySettingFieldSpec(
        key="default_reasoning_summary",
        category="llm",
        value_type="optional_str",
        label="默认推理摘要模式",
        description="Responses API 推理摘要默认策略。",
        allowed_values=("auto", "concise", "detailed"),
    ),
    GatewaySettingFieldSpec(
        key="openai_api_base",
        category="llm",
        value_type="url",
        label="OpenAI / 兼容网关 Base URL",
        description="OpenAI Chat Completions、Responses 与兼容网关默认地址（留空使用官方地址）。",
    ),
    GatewaySettingFieldSpec(
        key="openai_api_key",
        category="llm",
        value_type="secret_str",
        label="OpenAI / 兼容网关 API Key",
        description="平台默认 OpenAI / 兼容网关密钥（加密存储）。",
    ),
    GatewaySettingFieldSpec(
        key="openai_api_fallbacks",
        category="llm",
        value_type="gateway_endpoint_list",
        label="OpenAI / 兼容备用网关列表",
        description="主 OpenAI / 兼容网关不可用时按优先级自动故障切换的备用网关列表（密钥 Fernet 加密存储，支持协议与模型名映射）。",
        empty_value=[],
    ),
    GatewaySettingFieldSpec(
        key="google_api_base",
        category="llm",
        value_type="url",
        label="Google Gemini Base URL",
        description="可选 Gemini API 反向代理地址（留空使用官方地址）。",
    ),
    GatewaySettingFieldSpec(
        key="google_api_key",
        category="llm",
        value_type="secret_str",
        label="Google Gemini API Key",
        description="平台默认 Gemini / Gemma / Live 密钥（加密存储）。",
    ),
    GatewaySettingFieldSpec(
        key="google_api_fallbacks",
        category="llm",
        value_type="gateway_endpoint_list",
        label="Google Gemini 备用网关列表",
        description="主 Gemini 网关不可用时按优先级自动故障切换的备用网关列表（密钥 Fernet 加密存储，支持协议与模型名映射）。",
        empty_value=[],
    ),
    GatewaySettingFieldSpec(
        key="anthropic_api_base",
        category="llm",
        value_type="url",
        label="Anthropic Claude Base URL",
        description="可选 Anthropic API 反向代理地址（留空使用官方地址）。",
    ),
    GatewaySettingFieldSpec(
        key="anthropic_api_key",
        category="llm",
        value_type="secret_str",
        label="Anthropic Claude API Key",
        description="平台默认 Claude 密钥（加密存储）。",
    ),
    GatewaySettingFieldSpec(
        key="anthropic_api_fallbacks",
        category="llm",
        value_type="gateway_endpoint_list",
        label="Anthropic Claude 备用网关列表",
        description="主 Anthropic 网关不可用时按优先级自动故障切换的备用网关列表（密钥 Fernet 加密存储，支持协议与模型名映射）。",
        empty_value=[],
    ),
    GatewaySettingFieldSpec(
        key="deepseek_api_base",
        category="llm",
        value_type="url",
        label="DeepSeek Base URL",
        description="可选 DeepSeek API 网关地址（留空使用官方地址）。",
    ),
    GatewaySettingFieldSpec(
        key="deepseek_api_key",
        category="llm",
        value_type="secret_str",
        label="DeepSeek API Key",
        description="平台默认 DeepSeek 密钥（加密存储）。",
    ),
    GatewaySettingFieldSpec(
        key="deepseek_api_fallbacks",
        category="llm",
        value_type="gateway_endpoint_list",
        label="DeepSeek 备用网关列表",
        description="主 DeepSeek 网关不可用时按优先级自动故障切换的备用网关列表（密钥 Fernet 加密存储，支持协议与模型名映射）。",
        empty_value=[],
    ),
    GatewaySettingFieldSpec(
        key="llm_gateway_cooldown_seconds",
        category="llm",
        value_type="int",
        label="语言模型网关故障冷却时间（秒）",
        description="语言模型网关发生连接/5xx/429/鉴权/可用性故障后进入短时熔断冷却的秒数（0 表示关闭熔断，仅按优先级顺序切换）。",
        min_value=0.0,
        max_value=3600.0,
    ),
    # --- Media Gateways (14) ---
    GatewaySettingFieldSpec(
        key="image_gateway_base_url",
        category="media",
        value_type="url",
        label="图片网关 Base URL",
        description="OpenAI Images 兼容生图网关地址（例如 https://api.openai.com/v1 或兼容网关 Base URL）。",
    ),
    GatewaySettingFieldSpec(
        key="image_gateway_api_key",
        category="media",
        value_type="secret_str",
        label="图片网关 API Key",
        description="平台内置生图网关密钥（加密存储）。",
    ),
    GatewaySettingFieldSpec(
        key="image_gateway_fallbacks",
        category="media",
        value_type="gateway_endpoint_list",
        label="图片备用网关列表",
        description="主图片网关不可用时按优先级自动故障切换的备用网关列表（密钥 Fernet 加密存储，支持模型名映射）。",
        empty_value=[],
    ),
    GatewaySettingFieldSpec(
        key="default_image_model",
        category="media",
        value_type="str",
        label="默认图片模型",
        description="调用生图未显式指定模型时使用的逻辑模型 Key。",
        required=True,
    ),
    GatewaySettingFieldSpec(
        key="image_request_timeout_seconds",
        category="media",
        value_type="float",
        label="生图请求超时（秒）",
        description="单次图片生成上游请求超时上限。",
        min_value=1.0,
        max_value=600.0,
    ),
    GatewaySettingFieldSpec(
        key="video_gateway_base_url",
        category="media",
        value_type="url",
        label="视频网关 Base URL",
        description="异步视频任务网关地址（OpenAI 或兼容异步视频网关 Base URL）。",
    ),
    GatewaySettingFieldSpec(
        key="video_gateway_api_key",
        category="media",
        value_type="secret_str",
        label="视频网关 API Key",
        description="平台内置视频网关密钥（加密存储）。",
    ),
    GatewaySettingFieldSpec(
        key="video_gateway_fallbacks",
        category="media",
        value_type="gateway_endpoint_list",
        label="视频备用网关列表",
        description="主视频网关不可用时按优先级自动故障切换的备用网关列表（密钥 Fernet 加密存储，支持协议与模型名映射）。",
        empty_value=[],
    ),
    GatewaySettingFieldSpec(
        key="default_video_model",
        category="media",
        value_type="str",
        label="默认视频模型",
        description="调用视频生成未显式指定模型时使用的逻辑模型 Key。",
        required=True,
    ),
    GatewaySettingFieldSpec(
        key="apimart_webhook_base_url",
        category="media",
        value_type="url",
        label="APIMart Webhook 回调基址",
        description="平台对外公网 HTTPS 基址，用于接收异步视频任务状态回调。",
    ),
    GatewaySettingFieldSpec(
        key="apimart_webhook_secrets",
        category="media",
        value_type="secret_str_list",
        label="APIMart Webhook 签名密钥",
        description="支持多个 HMAC 密钥（每行一个，用于密钥平滑轮换，加密存储）。",
    ),
    GatewaySettingFieldSpec(
        key="media_gateway_cooldown_seconds",
        category="media",
        value_type="int",
        label="媒体网关故障冷却时间（秒）",
        description="媒体网关发生连接/5xx/429/鉴权故障后进入短时熔断冷却的秒数（0 表示关闭熔断，仅按优先级顺序切换）。",
        min_value=0.0,
        max_value=3600.0,
    ),
    GatewaySettingFieldSpec(
        key="media_task_poll_interval_seconds",
        category="media",
        value_type="float",
        label="媒体任务轮询间隔（秒）",
        description="后台恢复任务轮询异步视频状态的间隔秒数。",
        min_value=1.0,
        max_value=300.0,
    ),
    GatewaySettingFieldSpec(
        key="media_task_timeout_seconds",
        category="media",
        value_type="int",
        label="媒体任务总超时（秒）",
        description="异步视频任务超过该时间未完成则自动失败并退回积分。",
        min_value=30.0,
        max_value=7200.0,
    ),
    # --- Embedding Gateways (4) ---
    GatewaySettingFieldSpec(
        key="embedding_provider",
        category="embedding",
        value_type="str",
        label="Embedding Provider",
        description="向量嵌入计算提供商。",
        required=True,
        allowed_values=("local", "gemini", "openai", "openai_compatible", "litellm"),
    ),
    GatewaySettingFieldSpec(
        key="embedding_model",
        category="embedding",
        value_type="optional_str",
        label="Embedding 模型名称",
        description="例如 Qwen/Qwen3-VL-Embedding-8B 或 text-embedding-3-small。",
    ),
    GatewaySettingFieldSpec(
        key="embedding_api_base",
        category="embedding",
        value_type="url",
        label="Embedding Base URL",
        description="OpenAI 兼容 Embedding 网关地址（例如 https://api.siliconflow.cn/v1）。",
    ),
    GatewaySettingFieldSpec(
        key="embedding_api_key",
        category="embedding",
        value_type="secret_str",
        label="Embedding API Key",
        description="Embedding 服务密钥（加密存储）。",
    ),
    # --- Live Speech & Sandbox (4) ---
    GatewaySettingFieldSpec(
        key="dashscope_api_base",
        category="speech_sandbox",
        value_type="url",
        label="DashScope Base URL",
        description="阿里云通义千问实时语音 WebSocket / API 基址。",
    ),
    GatewaySettingFieldSpec(
        key="dashscope_api_key",
        category="speech_sandbox",
        value_type="secret_str",
        label="DashScope API Key",
        description="阿里云 DashScope 密钥（加密存储）。",
    ),
    GatewaySettingFieldSpec(
        key="elevenlabs_api_key",
        category="speech_sandbox",
        value_type="secret_str",
        label="ElevenLabs API Key",
        description="ElevenLabs 实时 STT/TTS 密钥（加密存储）。",
    ),
    GatewaySettingFieldSpec(
        key="e2b_api_key",
        category="speech_sandbox",
        value_type="secret_str",
        label="E2B Sandbox API Key",
        description="平台内置 E2B 代码沙箱执行环境密钥（加密存储）。",
    ),
    # --- Payment Gateways (21: 18 DB-only + 3 env-fallback) ---
    GatewaySettingFieldSpec(
        key="billing_checkout_base_url",
        category="payment",
        value_type="url",
        label="支付回调与返回公网基址",
        description="用于拼接支付宝/微信异步回调与回跳地址，生产环境须为 https:// 域名（无尾斜杠或路径）。",
        required=True,
        empty_value="http://localhost:8080",
    ),
    GatewaySettingFieldSpec(
        key="billing_usd_cny_rate",
        category="payment",
        value_type="float",
        label="USD/CNY 结算汇率",
        description="将美元套餐/充值金额折算为人民币分（向上取整）的结算汇率。",
        required=True,
        min_value=0.01,
        max_value=100.0,
    ),
    GatewaySettingFieldSpec(
        key="billing_order_expire_minutes",
        category="payment",
        value_type="int",
        label="支付订单过期时间（分钟）",
        description="未支付订单自动失效的时长（1–1440 分钟）。",
        required=True,
        min_value=1,
        max_value=1440,
    ),
    GatewaySettingFieldSpec(
        key="alipay_enabled",
        category="payment",
        value_type="bool",
        label="启用支付宝支付",
        description="开启后开发者收银台将展示支付宝网页支付（RSA2）。",
    ),
    GatewaySettingFieldSpec(
        key="alipay_app_id",
        category="payment",
        value_type="optional_str",
        label="支付宝 AppID",
        description="支付宝开放平台应用 AppID。",
    ),
    GatewaySettingFieldSpec(
        key="alipay_gateway_url",
        category="payment",
        value_type="url",
        label="支付宝网关地址",
        description="正式：https://openapi.alipay.com/gateway.do；沙箱：https://openapi-sandbox.dl.alipaydev.com/gateway.do。",
        required=True,
        empty_value="https://openapi.alipay.com/gateway.do",
    ),
    GatewaySettingFieldSpec(
        key="alipay_seller_id",
        category="payment",
        value_type="optional_str",
        label="支付宝 Seller ID（可选）",
        description="可选校验通知中的 seller_id（2088...）是否与商户一致。",
    ),
    GatewaySettingFieldSpec(
        key="alipay_app_private_key",
        category="payment",
        value_type="secret_str",
        label="支付宝应用私钥（RSA2）",
        description="用于对下单请求进行 RSA2 签名的应用私钥（PEM 或裸 Base64，加密存储）。",
    ),
    GatewaySettingFieldSpec(
        key="alipay_public_key",
        category="payment",
        value_type="secret_str",
        label="支付宝公钥（注意非应用公钥）",
        description="用于验签支付宝响应和异步通知的支付宝公钥（加密存储）。",
    ),
    GatewaySettingFieldSpec(
        key="wechat_pay_enabled",
        category="payment",
        value_type="bool",
        label="启用微信支付 v3",
        description="开启后开发者收银台将展示微信 Native 扫码支付。",
    ),
    GatewaySettingFieldSpec(
        key="wechat_pay_app_id",
        category="payment",
        value_type="optional_str",
        label="微信支付 AppID",
        description="绑定的公众号 / 移动应用 / 开放平台 AppID。",
    ),
    GatewaySettingFieldSpec(
        key="wechat_pay_mch_id",
        category="payment",
        value_type="optional_str",
        label="微信支付商户号（MchID）",
        description="微信支付商户平台 10 位商户号。",
    ),
    GatewaySettingFieldSpec(
        key="wechat_pay_gateway_url",
        category="payment",
        value_type="url",
        label="微信支付 API 地址",
        description="默认 https://api.mch.weixin.qq.com。",
        required=True,
        empty_value="https://api.mch.weixin.qq.com",
    ),
    GatewaySettingFieldSpec(
        key="wechat_pay_merchant_certificate_serial_no",
        category="payment",
        value_type="optional_str",
        label="商户 API 证书序列号",
        description="微信支付商户 API 证书序列号，用于 v3 请求签名头。",
    ),
    GatewaySettingFieldSpec(
        key="wechat_pay_merchant_private_key",
        category="payment",
        value_type="secret_str",
        label="商户 API 私钥（apiclient_key.pem）",
        description="微信支付商户私钥（PEM 或裸 Base64，加密存储）。",
    ),
    GatewaySettingFieldSpec(
        key="wechat_pay_api_v3_key",
        category="payment",
        value_type="secret_str",
        label="微信支付 API v3 密钥（32 字节）",
        description="用于解密 AEAD_AES_256_GCM 异步回调资源的 32 字节密钥（加密存储）。",
    ),
    GatewaySettingFieldSpec(
        key="wechat_pay_platform_certificate_serial_no",
        category="payment",
        value_type="optional_str",
        label="微信支付平台证书/公钥序列号",
        description="平台证书序列号或微信支付公钥 ID（PUB_KEY_ID_*）。",
    ),
    GatewaySettingFieldSpec(
        key="wechat_pay_platform_public_key",
        category="payment",
        value_type="secret_str",
        label="微信支付平台证书/公钥 PEM",
        description="用于验签微信支付 v3 响应与回调的平台证书或公钥（加密存储）。",
    ),
    GatewaySettingFieldSpec(
        key="stripe_secret_key",
        category="payment",
        value_type="secret_str",
        label="Stripe Secret Key",
        description="Stripe API 密钥（sk_live_* / sk_test_*，加密存储；留空回退 .env）。",
    ),
    GatewaySettingFieldSpec(
        key="stripe_webhook_secret",
        category="payment",
        value_type="secret_str",
        label="Stripe Webhook Signing Secret",
        description="Stripe Webhook 验签密钥（whsec_*，加密存储；留空回退 .env）。",
    ),
    GatewaySettingFieldSpec(
        key="stripe_allow_cn_wallets",
        category="payment",
        value_type="bool",
        label="Stripe 同时启用 Alipay / WeChat Pay",
        description="开启后 Stripe Checkout 会同时传递 card / alipay / wechat_pay 支付方式（需 Stripe 账户已开通）。",
    ),
)

PLATFORM_GATEWAY_FIELDS_BY_KEY: dict[str, GatewaySettingFieldSpec] = {
    spec.key: spec for spec in PLATFORM_GATEWAY_FIELDS
}

if frozenset(PLATFORM_GATEWAY_FIELDS_BY_KEY.keys()) != PLATFORM_GATEWAY_MANAGED_KEYS:
    raise RuntimeError(
        "PLATFORM_GATEWAY_FIELDS keys must match config.PLATFORM_GATEWAY_MANAGED_KEYS exactly"
    )


def _clone_value(value: Any) -> Any:
    if isinstance(value, list):
        return list(value)
    if isinstance(value, dict):
        return dict(value)
    return value


_FALLBACK_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{1,63}$")
_MEDIA_COOLDOWN_KEY_PREFIX = "agui:media_gw:cooldown:"
_LLM_COOLDOWN_KEY_PREFIX = "agui:llm_gw:cooldown:"

_FALLBACK_POOL_SPECS: dict[str, dict[str, Any]] = {
    "image_gateway_fallbacks": {
        "kind": "media",
        "require_api_base": True,
        "default_provider": "openai_images",
        "id_prefix": "img-gw",
        "allowed_providers": frozenset({"openai_images"}),
    },
    "video_gateway_fallbacks": {
        "kind": "media",
        "require_api_base": True,
        "default_provider": "openai_async_videos",
        "id_prefix": "vid-gw",
        "allowed_providers": frozenset({"openai_async_videos", "openai_videos", "apimart_video"}),
    },
    "openai_api_fallbacks": {
        "kind": "llm",
        "family": "openai",
        "require_api_base": False,
        "default_provider": "",
        "id_prefix": "oai-gw",
        "allowed_providers": frozenset(
            {"", "openai_native", "openai_responses", "azure_openai_responses", "openai", "openai_compatible"}
        ),
    },
    "google_api_fallbacks": {
        "kind": "llm",
        "family": "gemini",
        "require_api_base": False,
        "default_provider": "",
        "id_prefix": "gem-gw",
        "allowed_providers": frozenset({"", "gemini", "gemma", "openai_native", "openai_compatible"}),
    },
    "anthropic_api_fallbacks": {
        "kind": "llm",
        "family": "anthropic",
        "require_api_base": False,
        "default_provider": "",
        "id_prefix": "ant-gw",
        "allowed_providers": frozenset(
            {"", "anthropic_native", "anthropic", "openai_native", "openai_compatible"}
        ),
    },
    "deepseek_api_fallbacks": {
        "kind": "llm",
        "family": "deepseek",
        "require_api_base": False,
        "default_provider": "",
        "id_prefix": "ds-gw",
        "allowed_providers": frozenset({"", "deepseek", "openai_native", "openai_compatible"}),
    },
}

_LLM_FAMILY_KEY_GROUPS: tuple[tuple[str, str, str, str], ...] = (
    ("openai", "openai_api_base", "openai_api_key", "openai_api_fallbacks"),
    ("gemini", "google_api_base", "google_api_key", "google_api_fallbacks"),
    ("anthropic", "anthropic_api_base", "anthropic_api_key", "anthropic_api_fallbacks"),
    ("deepseek", "deepseek_api_base", "deepseek_api_key", "deepseek_api_fallbacks"),
)


def _is_non_empty_value(spec: GatewaySettingFieldSpec, value: Any) -> bool:
    if value is None:
        return False
    if spec.value_type == "secret_str_list":
        return isinstance(value, (list, tuple)) and any(str(x).strip() for x in value)
    if spec.value_type == "gateway_endpoint_list":
        return isinstance(value, list) and len(value) > 0
    if isinstance(value, str):
        return bool(value.strip())
    return True


def _redact_gateway_endpoint_list(entries: Any) -> list[dict[str, Any]]:
    if not isinstance(entries, list):
        return []
    out: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw_key = str(entry.get("api_key") or "").strip()
        out.append(
            {
                "id": str(entry.get("id") or ""),
                "name": str(entry.get("name") or entry.get("id") or ""),
                "gateway_provider": str(entry.get("gateway_provider") or ""),
                "api_base": str(entry.get("api_base") or ""),
                "priority": int(entry.get("priority") or 200),
                "enabled": bool(entry.get("enabled", True)),
                "model_map": dict(entry.get("model_map") or {}),
                "adapter_config": dict(entry.get("adapter_config") or {}),
                "has_api_key": bool(raw_key),
                "masked_api_key": CredentialVault.mask_secret(raw_key) if raw_key else None,
            }
        )
    return out


def _is_undefined_table_error(exc: BaseException) -> bool:
    orig = getattr(exc, "orig", None)
    sqlstate = getattr(orig, "sqlstate", None) or getattr(exc, "sqlstate", None)
    if sqlstate == "42P01":
        return True
    name = type(orig).__name__ if orig is not None else type(exc).__name__
    if name == "UndefinedTableError":
        return True
    return "platform_gateway_settings" in str(exc) and "does not exist" in str(exc).lower()


def _normalize_secret_list_input(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return []
        if stripped.startswith("["):
            parsed = json.loads(stripped)
            if not isinstance(parsed, list):
                raise DomainError("apimart_webhook_secrets must be a JSON array or list of strings")
            items = [str(x).strip() for x in parsed if str(x).strip()]
        else:
            items = [part.strip() for part in stripped.replace(",", "\n").splitlines() if part.strip()]
    elif isinstance(raw, (list, tuple, set)):
        items = [str(x).strip() for x in raw if str(x).strip()]
    else:
        raise DomainError("Expected a list of strings or newline-separated string")
    deduped: list[str] = []
    seen: set[str] = set()
    for item in items:
        if item not in seen:
            seen.add(item)
            deduped.append(item)
    return deduped


def _mask_setting_value(
    spec: GatewaySettingFieldSpec,
    value: Any,
) -> tuple[bool, Optional[str], Optional[int]]:
    if spec.value_type == "secret_str":
        text_val = str(value).strip() if value is not None else ""
        if not text_val:
            return False, None, None
        return True, CredentialVault.mask_secret(text_val), 1
    if spec.value_type == "secret_str_list":
        items = [str(x).strip() for x in (value or []) if str(x).strip()]
        if not items:
            return False, None, 0
        preview = ", ".join(CredentialVault.mask_secret(x) for x in items[:2])
        if len(items) > 2:
            preview = f"{preview} (+{len(items) - 2})"
        return True, preview, len(items)
    if spec.value_type == "gateway_endpoint_list":
        entries = [e for e in (value or []) if isinstance(e, dict)]
        if not entries:
            return False, None, 0
        enabled_count = sum(1 for e in entries if e.get("enabled", True))
        return True, f"{enabled_count}/{len(entries)} 已启用", len(entries)
    if spec.value_type == "bool":
        return bool(value), None, None
    if spec.value_type in ("int", "float"):
        return value is not None, None, None
    text_val = str(value).strip() if value is not None else ""
    return bool(text_val), None, None


class PlatformGatewayConfigService:
    """Manages encrypted DB overrides for platform built-in gateway settings."""

    def __init__(
        self,
        *,
        db_manager: DatabaseManager,
        credential_vault: CredentialVault,
        settings: Settings,
        redis_manager: Optional[RedisManager] = None,
        runner_adapter: Optional[Any] = None,
    ) -> None:
        self._db = db_manager
        self._vault = credential_vault
        self._settings = settings
        self._redis = redis_manager
        self._runner_adapter = runner_adapter
        self._instance_id = uuid.uuid4().hex
        self._reload_task: Optional[asyncio.Task[None]] = None

        self._default_baseline: dict[str, Any] = {
            spec.key: _clone_value(getattr(settings, spec.key))
            for spec in PLATFORM_GATEWAY_FIELDS
        }

    def _decrypt_row_value(self, spec: GatewaySettingFieldSpec, row: PlatformGatewaySettingModel) -> Any:
        if spec.is_secret:
            if not row.encrypted_value:
                if spec.value_type in ("secret_str_list", "gateway_endpoint_list"):
                    return []
                return None
            raw_json = self._vault.decrypt_secret(row.encrypted_value)
            parsed = json.loads(raw_json)
            if spec.value_type == "secret_str_list":
                return _normalize_secret_list_input(parsed)
            if spec.value_type == "gateway_endpoint_list":
                if not isinstance(parsed, list):
                    return []
                return [dict(item) for item in parsed if isinstance(item, dict)]
            if parsed is None:
                return None
            cleaned = str(parsed).strip()
            return cleaned or None
        raw_val = row.value_json
        if raw_val is None:
            return spec.empty_value
        if spec.value_type == "bool":
            return bool(raw_val)
        if spec.value_type == "int":
            return int(raw_val)
        if spec.value_type == "float":
            return float(raw_val)
        if spec.value_type == "url":
            cleaned = str(raw_val).strip().rstrip("/")
            return cleaned if cleaned else spec.empty_value
        cleaned = str(raw_val).strip()
        return cleaned if cleaned else spec.empty_value

    def _apply_effective_value(self, key: str, value: Any) -> None:
        setattr(self._settings, key, _clone_value(value))

    async def _fetch_rows(self) -> dict[str, PlatformGatewaySettingModel]:
        async with self._db.session(system=True) as db_session:
            rows = (
                await db_session.scalars(select(PlatformGatewaySettingModel))
            ).all()
            return {row.setting_key: row for row in rows}

    async def load_and_apply(self, *, invalidate_blueprints: bool = False) -> dict[str, Any]:
        """Load DB overrides, apply them onto `self._settings` in-place, and optionally flush caches."""
        try:
            rows_by_key = await self._fetch_rows()
        except Exception as exc:
            if _is_undefined_table_error(exc):
                logger.warning(
                    "platform_gateway_settings table does not exist yet; using system defaults"
                )
                rows_by_key = {}
            else:
                raise

        effective: dict[str, Any] = {}
        changed = False
        for spec in PLATFORM_GATEWAY_FIELDS:
            row = rows_by_key.get(spec.key)
            if row is not None:
                val = self._decrypt_row_value(spec, row)
            else:
                val = _clone_value(self._default_baseline[spec.key])
            if getattr(self._settings, spec.key) != val:
                changed = True
            self._apply_effective_value(spec.key, val)
            effective[spec.key] = _clone_value(val)

        if changed or invalidate_blueprints:
            current_ver = int(getattr(self._settings, "platform_gateway_config_version", 0))
            setattr(self._settings, "platform_gateway_config_version", current_ver + 1)
            if invalidate_blueprints and self._runner_adapter is not None:
                invalidator = getattr(self._runner_adapter, "invalidate_all_blueprints", None)
                if callable(invalidator):
                    invalidator()
        return effective

    async def get_snapshot(self) -> dict[str, Any]:
        """Return a redacted snapshot of all managed gateway settings and their provenance."""
        rows_by_key = await self._fetch_rows()
        items: list[dict[str, Any]] = []
        for spec in PLATFORM_GATEWAY_FIELDS:
            row = rows_by_key.get(spec.key)
            if row is not None:
                effective_val = self._decrypt_row_value(spec, row)
                source = "database"
                updated_at = row.updated_at.isoformat() if row.updated_at else None
            else:
                effective_val = _clone_value(self._default_baseline[spec.key])
                updated_at = None
                source = "default"

            is_configured, masked_value, secret_count = _mask_setting_value(spec, effective_val)
            items.append(
                {
                    "key": spec.key,
                    "category": spec.category,
                    "value_type": spec.value_type,
                    "is_secret": spec.is_secret,
                    "label": spec.label,
                    "description": spec.description,
                    "required": spec.required,
                    "value": (
                        _redact_gateway_endpoint_list(effective_val)
                        if spec.value_type == "gateway_endpoint_list"
                        else (None if spec.is_secret else _clone_value(effective_val))
                    ),
                    "is_configured": is_configured,
                    "masked_value": masked_value,
                    "secret_count": secret_count,
                    "source": source,
                    "updated_at": updated_at,
                    "allowed_values": list(spec.allowed_values) if spec.allowed_values else None,
                    "min_value": spec.min_value,
                    "max_value": spec.max_value,
                }
            )
        return {
            "version": int(getattr(self._settings, "platform_gateway_config_version", 0)),
            "categories": [
                {"key": c.key, "label": c.label, "description": c.description}
                for c in PLATFORM_GATEWAY_CATEGORIES
            ],
            "items": items,
        }

    async def _validate_gateway_endpoint_list(
        self,
        spec: GatewaySettingFieldSpec,
        raw_value: Any,
        existing_entries: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        if raw_value is None:
            return []
        if not isinstance(raw_value, list):
            raise DomainError(f"Setting '{spec.key}' must be a list of fallback gateway objects")
        if len(raw_value) > 20:
            raise DomainError(f"Setting '{spec.key}' supports at most 20 fallback gateways")

        from saas_agent.agent_runtime.model_router import normalize_provider_name
        from saas_agent.media_engine.providers import validate_adapter_config

        pool_spec = _FALLBACK_POOL_SPECS.get(spec.key)
        if pool_spec is None:
            raise DomainError(f"Unsupported gateway_endpoint_list setting '{spec.key}'")

        is_llm = pool_spec["kind"] == "llm"
        require_api_base = bool(pool_spec["require_api_base"])
        default_provider = str(pool_spec["default_provider"])
        id_prefix = str(pool_spec["id_prefix"])
        allowed_providers = pool_spec["allowed_providers"]
        allow_private = bool(
            self._settings.allow_private_mcp_urls or not self._settings.is_production
        )
        existing_by_id = {
            str(e["id"]): e
            for e in (existing_entries or [])
            if isinstance(e, dict) and e.get("id")
        }
        seen_ids: set[str] = set()
        normalized: list[tuple[int, int, dict[str, Any]]] = []

        for idx, entry in enumerate(raw_value):
            if not isinstance(entry, dict):
                raise DomainError(f"Fallback gateway entry #{idx + 1} in '{spec.key}' must be an object")

            raw_id = str(entry.get("id") or "").strip()
            if not raw_id:
                gw_id = f"{id_prefix}-{uuid.uuid4().hex[:8]}"
            else:
                if not _FALLBACK_ID_RE.match(raw_id):
                    raise DomainError(
                        f"Fallback gateway id '{raw_id}' must match {_FALLBACK_ID_RE.pattern}"
                    )
                gw_id = raw_id
            if gw_id in seen_ids:
                raise DomainError(f"Duplicate fallback gateway id '{gw_id}' in '{spec.key}'")
            seen_ids.add(gw_id)

            raw_name = str(entry.get("name") or "").strip() or gw_id
            if len(raw_name) > 80:
                raise DomainError(f"Fallback gateway name '{raw_name[:20]}...' exceeds 80 characters")

            raw_prov_input = str(entry.get("gateway_provider") or "").strip()
            if is_llm:
                raw_prov = normalize_provider_name(raw_prov_input) if raw_prov_input else default_provider
            else:
                raw_prov = (raw_prov_input or default_provider).lower()
            if raw_prov not in allowed_providers:
                raise DomainError(
                    f"Fallback gateway '{raw_name}' has unsupported gateway_provider '{raw_prov}'. "
                    f"Allowed: {sorted(allowed_providers)}"
                )
            if not is_llm and raw_prov == "apimart_video":
                raw_prov = "openai_async_videos"

            raw_base = entry.get("api_base")
            if raw_base is None or (isinstance(raw_base, str) and not raw_base.strip()):
                if require_api_base:
                    raise DomainError(f"Fallback gateway '{raw_name}' requires a valid api_base URL")
                safe_base = ""
            elif not isinstance(raw_base, str):
                raise DomainError(f"Fallback gateway '{raw_name}' api_base must be a URL string")
            else:
                safe_base = (
                    await async_validate_remote_url(raw_base.strip().rstrip("/"), allow_private=allow_private)
                ).rstrip("/")

            raw_key = entry.get("api_key")
            clean_key = raw_key.strip() if isinstance(raw_key, str) else ""
            if not clean_key:
                prev_entry = existing_by_id.get(gw_id)
                prev_key = str(prev_entry.get("api_key") or "").strip() if prev_entry else ""
                if prev_key:
                    clean_key = prev_key
                else:
                    raise DomainError(f"Fallback gateway '{raw_name}' requires an api_key")

            raw_priority = entry.get("priority", 200 + idx * 10)
            if isinstance(raw_priority, bool):
                raise DomainError(f"Fallback gateway '{raw_name}' priority must be an integer")
            try:
                priority = int(raw_priority)
            except (TypeError, ValueError) as exc:
                raise DomainError(
                    f"Fallback gateway '{raw_name}' priority must be an integer"
                ) from exc
            if priority < 1:
                raise DomainError(f"Fallback gateway '{raw_name}' priority must be >= 1")

            enabled_val = entry.get("enabled", True)
            if not isinstance(enabled_val, bool):
                raise DomainError(f"Fallback gateway '{raw_name}' enabled must be a boolean")

            raw_model_map = entry.get("model_map")
            clean_model_map: dict[str, str] = {}
            if raw_model_map is not None:
                if not isinstance(raw_model_map, dict):
                    raise DomainError(
                        f"Fallback gateway '{raw_name}' model_map must be a JSON object"
                    )
                for mk, uv in raw_model_map.items():
                    if not isinstance(mk, str) or not isinstance(uv, str):
                        raise DomainError(
                            f"Fallback gateway '{raw_name}' model_map keys and values must be strings"
                        )
                    ck = mk.strip()
                    cv = uv.strip()
                    if ck and cv:
                        clean_model_map[ck] = cv

            clean_adapter_cfg = (
                {} if is_llm and not entry.get("adapter_config") else validate_adapter_config(entry.get("adapter_config"))
            )
            normalized.append(
                (
                    priority,
                    idx,
                    {
                        "id": gw_id,
                        "name": raw_name,
                        "gateway_provider": raw_prov,
                        "api_base": safe_base,
                        "api_key": clean_key,
                        "priority": priority,
                        "enabled": enabled_val,
                        "model_map": clean_model_map,
                        "adapter_config": clean_adapter_cfg,
                    },
                )
            )

        normalized.sort(key=lambda item: (item[0], item[1]))
        return [item[2] for item in normalized]

    async def _validate_setting_value(
        self,
        spec: GatewaySettingFieldSpec,
        raw_value: Any,
        *,
        existing_value: Any = None,
    ) -> Any:
        if spec.value_type == "secret_str":
            if raw_value is None:
                return None
            if not isinstance(raw_value, str):
                raise DomainError(f"Setting '{spec.key}' must be a string or null")
            cleaned = raw_value.strip()
            return cleaned or None

        if spec.value_type == "secret_str_list":
            return _normalize_secret_list_input(raw_value)

        if spec.value_type == "gateway_endpoint_list":
            existing_list = existing_value if isinstance(existing_value, list) else []
            return await self._validate_gateway_endpoint_list(spec, raw_value, existing_list)

        if spec.value_type == "url":
            if raw_value is None:
                return spec.empty_value
            if not isinstance(raw_value, str):
                raise DomainError(f"Setting '{spec.key}' must be a URL string or null")
            cleaned = raw_value.strip().rstrip("/")
            if not cleaned:
                return spec.empty_value
            allow_private = bool(
                self._settings.allow_private_mcp_urls or not self._settings.is_production
            )
            safe_url = await async_validate_remote_url(cleaned, allow_private=allow_private)
            return safe_url.rstrip("/")

        if spec.value_type == "str":
            if raw_value is None:
                raise DomainError(f"Setting '{spec.key}' cannot be empty")
            cleaned = str(raw_value).strip()
            if spec.required and not cleaned:
                raise DomainError(f"Setting '{spec.key}' cannot be empty")
            if spec.allowed_values and cleaned not in spec.allowed_values:
                raise DomainError(
                    f"Setting '{spec.key}' must be one of: {', '.join(spec.allowed_values)}"
                )
            return cleaned

        if spec.value_type == "optional_str":
            if raw_value is None:
                return None
            cleaned = str(raw_value).strip()
            if not cleaned:
                return None
            if spec.allowed_values and cleaned not in spec.allowed_values:
                raise DomainError(
                    f"Setting '{spec.key}' must be one of: {', '.join(spec.allowed_values)}"
                )
            return cleaned

        if spec.value_type == "bool":
            if isinstance(raw_value, bool):
                return raw_value
            if isinstance(raw_value, str):
                lower = raw_value.strip().lower()
                if lower in ("true", "1", "yes", "on"):
                    return True
                if lower in ("false", "0", "no", "off", ""):
                    return False
            raise DomainError(f"Setting '{spec.key}' must be a boolean")

        if spec.value_type == "int":
            if raw_value is None or raw_value == "":
                raise DomainError(f"Setting '{spec.key}' must be an integer")
            if isinstance(raw_value, bool):
                raise DomainError(f"Setting '{spec.key}' must be an integer")
            try:
                num = int(raw_value)
            except (TypeError, ValueError) as exc:
                raise DomainError(f"Setting '{spec.key}' must be an integer") from exc
            if spec.min_value is not None and num < spec.min_value:
                raise DomainError(f"Setting '{spec.key}' must be >= {int(spec.min_value)}")
            if spec.max_value is not None and num > spec.max_value:
                raise DomainError(f"Setting '{spec.key}' must be <= {int(spec.max_value)}")
            return num

        if spec.value_type == "float":
            if raw_value is None or raw_value == "":
                raise DomainError(f"Setting '{spec.key}' must be a number")
            if isinstance(raw_value, bool):
                raise DomainError(f"Setting '{spec.key}' must be a number")
            try:
                num_f = float(raw_value)
            except (TypeError, ValueError) as exc:
                raise DomainError(f"Setting '{spec.key}' must be a number") from exc
            if spec.min_value is not None and num_f < spec.min_value:
                raise DomainError(f"Setting '{spec.key}' must be >= {spec.min_value}")
            if spec.max_value is not None and num_f > spec.max_value:
                raise DomainError(f"Setting '{spec.key}' must be <= {spec.max_value}")
            return num_f

        raise DomainError(f"Unsupported value type '{spec.value_type}' for '{spec.key}'")

    def _encode_row_values(
        self,
        spec: GatewaySettingFieldSpec,
        validated_value: Any,
    ) -> tuple[Optional[Any], Optional[str]]:
        if spec.is_secret:
            if not _is_non_empty_value(spec, validated_value):
                return None, None
            encrypted = self._vault.encrypt_secret(json.dumps(validated_value))
            return None, encrypted
        return validated_value, None

    async def _sync_global_media_bindings(
        self,
        db_session: Any,
        *,
        gateway_providers: tuple[str, ...],
        prev_base: Optional[str],
        new_base: str,
    ) -> int:
        prev_clean = (prev_base or "").strip().rstrip("/")
        stmt = (
            select(MediaGatewayBindingModel)
            .where(
                MediaGatewayBindingModel.app_id.is_(None),
                MediaGatewayBindingModel.gateway_provider.in_(gateway_providers),
            )
        )
        rows = (await db_session.scalars(stmt)).all()
        updated_count = 0
        for row in rows:
            cur_base = (row.api_base or "").strip().rstrip("/")
            if not cur_base or (prev_clean and cur_base == prev_clean):
                row.api_base = new_base
                row.updated_at = utcnow()
                updated_count += 1
        return updated_count

    async def update_settings(
        self,
        *,
        values: dict[str, Any],
        reset_keys: list[str] | tuple[str, ...] = (),
        actor_user_id: Optional[uuid.UUID] = None,
        sync_global_media_bindings: bool = True,
    ) -> dict[str, Any]:
        """Validate, encrypt/store DB overrides, sync media bindings, reload runtime, and broadcast."""
        unknown_vals = [k for k in values if k not in PLATFORM_GATEWAY_FIELDS_BY_KEY]
        if unknown_vals:
            raise DomainError(f"Unknown platform gateway setting key(s): {', '.join(sorted(unknown_vals))}")
        unknown_resets = [k for k in reset_keys if k not in PLATFORM_GATEWAY_FIELDS_BY_KEY]
        if unknown_resets:
            raise DomainError(
                f"Unknown platform gateway reset key(s): {', '.join(sorted(unknown_resets))}"
            )

        prev_image_base = (self._settings.image_gateway_base_url or "").strip().rstrip("/")
        prev_video_base = (self._settings.video_gateway_base_url or "").strip().rstrip("/")
        synced_bindings = 0

        existing_rows_snapshot = await self._fetch_rows()
        validated: dict[str, Any] = {}
        for key, raw_val in values.items():
            spec = PLATFORM_GATEWAY_FIELDS_BY_KEY[key]
            existing_val: Any = None
            if spec.value_type == "gateway_endpoint_list" and key in existing_rows_snapshot:
                existing_val = self._decrypt_row_value(spec, existing_rows_snapshot[key])
            elif spec.value_type == "gateway_endpoint_list":
                existing_val = _clone_value(getattr(self._settings, key, []))
            validated[key] = await self._validate_setting_value(
                spec, raw_val, existing_value=existing_val
            )

        async with self._db.session(system=True) as db_session:
            existing_rows = {
                row.setting_key: row
                for row in (
                    await db_session.scalars(select(PlatformGatewaySettingModel))
                ).all()
            }

            if reset_keys:
                reset_set = {k for k in reset_keys if k not in validated}
                if reset_set:
                    await db_session.execute(
                        delete(PlatformGatewaySettingModel).where(
                            PlatformGatewaySettingModel.setting_key.in_(reset_set)
                        )
                    )

            now = utcnow()
            for key, clean_val in validated.items():
                spec = PLATFORM_GATEWAY_FIELDS_BY_KEY[key]
                row = existing_rows.get(key)
                if spec.is_secret and not _is_non_empty_value(spec, clean_val):
                    if row is not None:
                        await db_session.delete(row)
                    continue
                val_json, enc_val = self._encode_row_values(spec, clean_val)
                if row is None:
                    db_session.add(
                        PlatformGatewaySettingModel(
                            setting_key=key,
                            category=spec.category,
                            is_secret=spec.is_secret,
                            value_json=val_json,
                            encrypted_value=enc_val,
                            updated_by_user_id=actor_user_id,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                else:
                    row.category = spec.category
                    row.is_secret = spec.is_secret
                    row.value_json = val_json
                    row.encrypted_value = enc_val
                    row.updated_by_user_id = actor_user_id
                    row.updated_at = now

            if sync_global_media_bindings:
                if "image_gateway_base_url" in validated:
                    new_img = (validated["image_gateway_base_url"] or "").strip().rstrip("/")
                    if new_img and new_img != prev_image_base:
                        synced_bindings += await self._sync_global_media_bindings(
                            db_session,
                            gateway_providers=("openai_images",),
                            prev_base=prev_image_base,
                            new_base=new_img,
                        )
                if "video_gateway_base_url" in validated:
                    new_vid = (validated["video_gateway_base_url"] or "").strip().rstrip("/")
                    if new_vid and new_vid != prev_video_base:
                        synced_bindings += await self._sync_global_media_bindings(
                            db_session,
                            gateway_providers=("apimart_video", "openai_async_videos"),
                            prev_base=prev_video_base,
                            new_base=new_vid,
                        )
            await db_session.flush()

        await self.load_and_apply(invalidate_blueprints=True)
        await self._clear_affected_media_cooldowns(
            changed_keys=set(validated.keys()) | set(reset_keys),
            existing_rows=existing_rows_snapshot,
            validated=validated,
        )
        await self._clear_affected_llm_cooldowns(
            changed_keys=set(validated.keys()) | set(reset_keys),
            existing_rows=existing_rows_snapshot,
            validated=validated,
        )
        await self._broadcast_reload()
        snapshot = await self.get_snapshot()
        snapshot["synced_media_bindings"] = synced_bindings
        return snapshot

    async def _clear_affected_llm_cooldowns(
        self,
        *,
        changed_keys: set[str],
        existing_rows: dict[str, PlatformGatewaySettingModel],
        validated: dict[str, Any],
    ) -> None:
        if self._redis is None:
            return
        channel_ids: set[str] = set()
        for family, base_key, secret_key, fb_key in _LLM_FAMILY_KEY_GROUPS:
            if changed_keys & {base_key, secret_key}:
                channel_ids.add(f"platform_primary:{family}")
            if fb_key in changed_keys:
                spec = PLATFORM_GATEWAY_FIELDS_BY_KEY[fb_key]
                if fb_key in existing_rows:
                    for entry in self._decrypt_row_value(spec, existing_rows[fb_key]) or []:
                        if isinstance(entry, dict) and entry.get("id"):
                            channel_ids.add(f"platform_fallback:{family}:{entry['id']}")
                for entry in validated.get(fb_key) or []:
                    if isinstance(entry, dict) and entry.get("id"):
                        channel_ids.add(f"platform_fallback:{family}:{entry['id']}")
        if not channel_ids:
            return
        try:
            keys = [f"{_LLM_COOLDOWN_KEY_PREFIX}{cid}" for cid in channel_ids]
            await self._redis.client.delete(*keys)
        except Exception:
            logger.warning("Failed clearing LLM gateway cooldown keys", exc_info=True)

    async def _clear_affected_media_cooldowns(
        self,
        *,
        changed_keys: set[str],
        existing_rows: dict[str, PlatformGatewaySettingModel],
        validated: dict[str, Any],
    ) -> None:
        if self._redis is None:
            return
        channel_ids: set[str] = set()
        if changed_keys & {"image_gateway_base_url", "image_gateway_api_key"}:
            channel_ids.add("platform_primary:image")
        if changed_keys & {"video_gateway_base_url", "video_gateway_api_key"}:
            channel_ids.add("platform_primary:video")
        for fb_key in ("image_gateway_fallbacks", "video_gateway_fallbacks"):
            if fb_key not in changed_keys:
                continue
            spec = PLATFORM_GATEWAY_FIELDS_BY_KEY[fb_key]
            if fb_key in existing_rows:
                for entry in self._decrypt_row_value(spec, existing_rows[fb_key]) or []:
                    if isinstance(entry, dict) and entry.get("id"):
                        channel_ids.add(f"platform_fallback:{entry['id']}")
            for entry in validated.get(fb_key) or []:
                if isinstance(entry, dict) and entry.get("id"):
                    channel_ids.add(f"platform_fallback:{entry['id']}")
        if not channel_ids:
            return
        try:
            keys = [f"{_MEDIA_COOLDOWN_KEY_PREFIX}{cid}" for cid in channel_ids]
            await self._redis.client.delete(*keys)
        except Exception:
            logger.warning("Failed clearing media gateway cooldown keys", exc_info=True)

    async def _broadcast_reload(self) -> None:
        if self._redis is None:
            return
        try:
            await self._redis.client.publish(
                self._redis.PLATFORM_GATEWAY_RELOAD_CHANNEL,
                json.dumps({"origin": self._instance_id}),
            )
        except Exception:
            logger.warning(
                "Failed broadcasting platform gateway reload event",
                exc_info=True,
            )

    def start_reload_listener(self) -> None:
        if self._redis is None:
            return
        if self._reload_task is None or self._reload_task.done():
            self._reload_task = asyncio.create_task(
                self._reload_loop(),
                name="platform-gateway-reload-listener",
            )

    async def _reload_loop(self) -> None:
        assert self._redis is not None
        channel = self._redis.PLATFORM_GATEWAY_RELOAD_CHANNEL
        while True:
            pubsub = self._redis.client.pubsub()
            try:
                await pubsub.subscribe(channel)
                async for msg in pubsub.listen():
                    if msg.get("type") != "message":
                        continue
                    raw = msg.get("data")
                    try:
                        payload = json.loads(
                            raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
                        )
                        if payload.get("origin") == self._instance_id:
                            continue
                        await self.load_and_apply(invalidate_blueprints=True)
                    except Exception:
                        logger.warning(
                            "Failed handling platform gateway reload message: %r",
                            raw,
                            exc_info=True,
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Platform gateway reload listener reconnecting: %s", exc)
                await asyncio.sleep(1.0)
            finally:
                with suppress(Exception):
                    await pubsub.unsubscribe(channel)
                with suppress(Exception):
                    await pubsub.aclose()

    async def stop_reload_listener(self) -> None:
        if self._reload_task is not None:
            self._reload_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._reload_task
            self._reload_task = None
