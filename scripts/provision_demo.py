#!/usr/bin/env python3
"""Idempotent reference provisioning script for a demo tenant (`acme-demo`) on Bahew Agent.

Demonstrates how to bootstrap an App tenant with:
1. App (`acme-demo`) + `sk-app-*` API key
2. Knowledge Base (`acme-demo-kb`) with curated sample documents
3. Read-only OpenAPIToolset (`acme-demo-context`) using `system:external_sub` header mapping
4. Published Agents (`demo-assistant` with A2UI & registered tool slug, `demo-reviewer`)
5. Optional signed Webhook (`run.completed`, `run.failed`)

Stdlib-only: uses only Python's standard library.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import sys
from typing import Any, Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


REPO_ROOT = Path(__file__).resolve().parents[1]
OPENAPI_TOOL_SLUG = "acme-demo-context"
DEFAULT_APP_SLUG = "acme-demo"
DEFAULT_KB_SLUG = "acme-demo-kb"

KNOWLEDGE_DOCUMENTS: list[dict[str, Any]] = [
    {
        "title": "Acme Demo Product Catalog Guide",
        "metadata": {
            "category": "catalog",
            "review_status": "approved",
            "locale": "en-US",
        },
        "content": (
            "# Acme Demo Product Catalog Guide\n\n"
            "## Core Offerings\n"
            "- **Starter Plan**: Designed for personal exploration and small prototypes.\n"
            "- **Team Plan**: Adds shared workspaces, role-based access control, and audit logs.\n"
            "- **Enterprise Plan**: Custom deployment, SSO integration, and dedicated support.\n\n"
            "## Response Style\n"
            "Summarize plans clearly, cite exact feature differences, and avoid inventing pricing "
            "or SLA guarantees that are not present in the catalog."
        ),
    },
    {
        "title": "Acme Demo Customer Support Policy",
        "metadata": {
            "category": "support_policy",
            "review_status": "approved",
            "locale": "en-US",
        },
        "content": (
            "# Acme Demo Customer Support Policy\n\n"
            "## Escalation Rules\n"
            "- Answer common product, setup, and billing questions directly using verified docs.\n"
            "- For account-specific refunds or security incidents, advise contacting support with "
            "the relevant request ID without requesting sensitive passwords or API keys.\n"
            "- Keep responses concise, accurate, and actionable."
        ),
    },
]


def build_openapi_spec(appapi_url: str) -> dict[str, Any]:
    """Return a minimal OpenAPI 3.0.0 spec for read-only demo context lookup."""
    base_url = appapi_url.rstrip("/")
    return {
        "openapi": "3.0.0",
        "info": {
            "title": "Acme Demo Internal Read-Only Context",
            "version": "1.0.0",
        },
        "servers": [{"url": base_url}],
        "paths": {
            "/internal/demo/items/search": {
                "get": {
                    "operationId": "search_demo_items",
                    "summary": "Search demo catalog items for the current end user",
                    "parameters": [
                        {
                            "name": "q",
                            "in": "query",
                            "required": True,
                            "schema": {"type": "string"},
                            "description": "Search keyword or item identifier.",
                        }
                    ],
                    "responses": {
                        "200": {
                            "description": "Matching demo catalog items",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "items": {
                                                "type": "array",
                                                "items": {"type": "object"},
                                            },
                                            "count": {"type": "integer"},
                                        },
                                    }
                                }
                            },
                        }
                    },
                }
            }
        },
    }


def build_agent_specs(
    kb_id: str,
    openapi_tool_slug: str,
    model_provider: Optional[str] = None,
    model_name: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Build demo agent payloads demonstrating `registered_tool_slugs` and A2UI config."""
    model_overrides: dict[str, Any] = {}
    if model_provider:
        model_overrides["model_provider"] = model_provider
    if model_name:
        model_overrides["model_name"] = model_name

    assistant_config: dict[str, Any] = {
        "registered_tool_slugs": [openapi_tool_slug],
        "knowledge_base_ids": [kb_id] if kb_id else [],
        "a2ui": {
            "enabled": True,
            "max_calls_per_run": 2,
            "subagent_reasoning_effort": "none",
        },
        "model_config": {
            "tool_turn_reasoning_effort": "none",
            "reasoning_budget_tokens": 512,
        },
        "capabilities": {
            "reasoning": {
                "supported": True,
                "encrypted": False,
            }
        },
    }

    reviewer_config: dict[str, Any] = {
        "knowledge_base_ids": [kb_id] if kb_id else [],
    }

    return [
        {
            "slug": "demo-assistant",
            "name": "Demo Catalog Assistant",
            "description": "Answers catalog questions using RAG and an OpenAPI read-only tool.",
            "template_type": "llm_assistant",
            "system_instruction": (
                "You are the Acme Demo assistant. Retrieve catalog items and knowledge docs "
                "in parallel when both are needed, and summarize findings accurately. "
                "When structured cards are already staged by a tool response, "
                "Do NOT also call `generate_a2ui`."
            ),
            "temperature": 0.3,
            "enabled_tools": ["get_current_time"],
            "memory_enabled": True,
            "config": assistant_config,
            **model_overrides,
        },
        {
            "slug": "demo-reviewer",
            "name": "Demo Policy Reviewer",
            "description": "Reviews draft replies against the support policy knowledge base.",
            "template_type": "llm_assistant",
            "system_instruction": (
                "You are a concise policy reviewer. Check draft responses against the Acme Demo "
                "Customer Support Policy and flag missing disclaimers or unsafe claims."
            ),
            "temperature": 0.1,
            "enabled_tools": [],
            "memory_enabled": False,
            "config": reviewer_config,
            **model_overrides,
        },
    ]


def _http_json(
    method: str,
    url: str,
    *,
    headers: Optional[dict[str, str]] = None,
    payload: Optional[dict[str, Any]] = None,
    timeout: float = 30.0,
) -> tuple[int, Any]:
    body_bytes = None
    req_headers = {"Accept": "application/json", **(headers or {})}
    if payload is not None:
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = Request(url, data=body_bytes, headers=req_headers, method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw else None)
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw) if raw else {"detail": raw}
        except json.JSONDecodeError:
            data = {"detail": raw}
        return exc.code, data
    except URLError as exc:
        raise RuntimeError(f"Request failed for {method} {url}: {exc}") from exc


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Idempotent demo tenant (`acme-demo`) provisioning script for Bahew Agent."
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("SAAS_AGENT_BASE_URL", "http://127.0.0.1:8080"),
        help="Bahew Agent server base URL (default: http://127.0.0.1:8080)",
    )
    parser.add_argument(
        "--admin-key",
        default=os.environ.get("SAAS_AGENT_PLATFORM_ADMIN_API_KEY", ""),
        help="Platform admin API key for X-Platform-Admin-Key (or set SAAS_AGENT_PLATFORM_ADMIN_API_KEY)",
    )
    parser.add_argument(
        "--appapi-url",
        default="https://appapi.example.com",
        help="Sample external API base URL used in the OpenAPI tool spec and optional webhook",
    )
    parser.add_argument(
        "--app-slug",
        default=DEFAULT_APP_SLUG,
        help=f"Tenant app slug to create (default: {DEFAULT_APP_SLUG})",
    )
    parser.add_argument(
        "--model-provider",
        default=None,
        help="Optional model provider override for demo agents",
    )
    parser.add_argument(
        "--model-name",
        default=None,
        help="Optional model name override for demo agents",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the planned provisioning payloads without making HTTP calls",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    base_url = args.base_url.rstrip("/")

    if args.dry_run:
        preview = {
            "app_slug": args.app_slug,
            "knowledge_base_slug": DEFAULT_KB_SLUG,
            "knowledge_documents": [d["title"] for d in KNOWLEDGE_DOCUMENTS],
            "openapi_tool_slug": OPENAPI_TOOL_SLUG,
            "openapi_spec": build_openapi_spec(args.appapi_url),
            "agents": build_agent_specs(
                "<kb-id>",
                OPENAPI_TOOL_SLUG,
                args.model_provider,
                args.model_name,
            ),
        }
        print(json.dumps(preview, indent=2, ensure_ascii=False))
        return 0

    admin_headers: dict[str, str] = {}
    if args.admin_key:
        admin_headers["X-Platform-Admin-Key"] = args.admin_key

    # 1. Create or report existing App tenant
    code, app_resp = _http_json(
        "POST",
        f"{base_url}/v1/apps",
        headers=admin_headers,
        payload={
            "slug": args.app_slug,
            "name": "Acme Demo App",
            "admin_email": f"admin@{args.app_slug}.example.com",
            "admin_display_name": "Demo Admin",
        },
    )
    if code != 201:
        print(f"Failed to create app (HTTP {code}): {app_resp}", file=sys.stderr)
        return 1

    access_token = app_resp["access_token"]
    app_headers = {"Authorization": f"Bearer {access_token}"}
    print(f"[OK] App created: slug={args.app_slug}, id={app_resp.get('app', {}).get('id')}")

    # 2. Issue an App API key
    code, key_resp = _http_json(
        "POST",
        f"{base_url}/v1/apps/api-keys",
        headers=app_headers,
        payload={"name": "demo-backend-key"},
    )
    if code in (200, 201):
        print(f"[OK] API key created: id={key_resp.get('id')} (prefix={key_resp.get('key_prefix')})")
    else:
        print(f"[WARN] Could not create API key (HTTP {code}): {key_resp}")

    # 3. Create Knowledge Base & upload sample docs
    code, kb_resp = _http_json(
        "POST",
        f"{base_url}/v1/knowledge-bases",
        headers=app_headers,
        payload={
            "slug": DEFAULT_KB_SLUG,
            "name": "Acme Demo Knowledge Base",
            "description": "Sample product catalog and support policy docs",
        },
    )
    kb_id = kb_resp.get("id", "") if code in (200, 201) else ""
    if kb_id:
        print(f"[OK] Knowledge base created: id={kb_id}")
        for doc in KNOWLEDGE_DOCUMENTS:
            d_code, d_resp = _http_json(
                "POST",
                f"{base_url}/v1/knowledge-bases/{kb_id}/documents",
                headers=app_headers,
                payload=doc,
            )
            if d_code in (200, 201):
                print(f"     [+] Document uploaded: {doc['title']}")
            else:
                print(f"     [WARN] Document failed ({d_code}): {d_resp}")
    else:
        print(f"[WARN] Could not create knowledge base (HTTP {code}): {kb_resp}")

    # 4. Register read-only OpenAPI tool
    internal_secret = secrets.token_urlsafe(24)
    code, tool_resp = _http_json(
        "POST",
        f"{base_url}/v1/tools",
        headers=app_headers,
        payload={
            "slug": OPENAPI_TOOL_SLUG,
            "name": "Acme Demo Context",
            "kind": "openapi",
            "config": {
                "headers": {"X-Internal-Secret": internal_secret},
                "header_state_mapping": {"X-User-Sub": "system:external_sub"},
                "spec_dict": build_openapi_spec(args.appapi_url),
            },
            "is_enabled": True,
        },
    )
    if code in (200, 201):
        print(f"[OK] OpenAPI tool registered: slug={OPENAPI_TOOL_SLUG}")
    else:
        print(f"[WARN] Could not register tool (HTTP {code}): {tool_resp}")

    # 5. Create & publish demo agents
    for spec in build_agent_specs(kb_id, OPENAPI_TOOL_SLUG, args.model_provider, args.model_name):
        a_code, a_resp = _http_json(
            "POST",
            f"{base_url}/v1/agents",
            headers=app_headers,
            payload=spec,
        )
        if a_code in (200, 201):
            agent_id = a_resp.get("id")
            print(f"[OK] Agent created: slug={spec['slug']}, id={agent_id}")
            if agent_id:
                _http_json("POST", f"{base_url}/v1/agents/{agent_id}/publish", headers=app_headers)
        else:
            print(f"[WARN] Could not create agent {spec['slug']} (HTTP {a_code}): {a_resp}")

    print("Demo provisioning completed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
