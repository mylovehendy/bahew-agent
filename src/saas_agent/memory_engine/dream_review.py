"""Cross-Session Structured User Profile & Dream Review Consolidation Helpers.

Adapted from Google's official `adk-recipes` `long-horizon-harness`
(`horizon/memory/user_profile.py` and `horizon/memory/dream_review.py`),
re-engineered for cloud-agnostic PostgreSQL `PostgresMemoryService` with zero
Vertex AI Memory Bank coupling.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import re
from typing import Any, Optional

from pydantic import BaseModel, Field

USER_PROFILE_CATEGORY = "user_profile"

_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)


class UserProfileData(BaseModel):
    """Structured per-(app_id, user_id) cross-session narrative profile."""

    summary: str = ""
    role: str = ""
    working_style: str = ""
    interests: list[str] = Field(default_factory=list)
    durable_facts: list[str] = Field(default_factory=list)

    def to_summary_text(self) -> str:
        """Flatten profile fields into canonical text suitable for safety scan and embeddings."""
        parts: list[str] = []
        if self.summary.strip():
            parts.append(self.summary.strip())
        if self.role.strip():
            parts.append(f"Role: {self.role.strip()}")
        if self.working_style.strip():
            parts.append(f"Working style: {self.working_style.strip()}")
        if self.interests:
            parts.append("Interests: " + ", ".join(x.strip() for x in self.interests if x.strip()))
        if self.durable_facts:
            parts.append("Facts: " + "; ".join(x.strip() for x in self.durable_facts if x.strip()))
        return "\n".join(parts).strip()


def coerce_user_profile(raw: Any) -> Optional[UserProfileData]:
    """Coerce a `UserProfileData`, dict, or string into `UserProfileData` if non-empty."""
    if raw is None:
        return None
    if isinstance(raw, UserProfileData):
        return raw if raw.to_summary_text() else None
    if isinstance(raw, Mapping):
        try:
            prof = UserProfileData.model_validate(dict(raw))
        except Exception:
            return None
        return prof if prof.to_summary_text() else None
    if isinstance(raw, str) and raw.strip():
        return UserProfileData(summary=raw.strip())
    return None


def render_user_profile(
    profile: UserProfileData | Mapping[str, Any] | str | None,
    *,
    include_lists: bool = False,
) -> Optional[str]:
    """Render `## User Profile` Markdown block.

    By default renders narrative fields only (`summary`, `role`, `working_style`) to
    avoid re-sending lists that relevance-ranked memory search already retrieves on demand.
    Falls back to rendering `interests`/`durable_facts` when all narrative fields are empty
    or when `include_lists=True`.
    """
    prof = coerce_user_profile(profile)
    if prof is None:
        return None

    lines: list[str] = []
    if prof.summary.strip():
        lines.append(prof.summary.strip())
    if prof.role.strip():
        lines.append(f"- **Role:** {prof.role.strip()}")
    if prof.working_style.strip():
        lines.append(f"- **Working style:** {prof.working_style.strip()}")

    has_narrative = bool(lines)
    if include_lists or not has_narrative:
        if prof.interests:
            clean = [i.strip() for i in prof.interests if i.strip()]
            if clean:
                lines.append(f"- **Interests:** {', '.join(clean)}")
        if prof.durable_facts:
            clean = [f.strip() for f in prof.durable_facts if f.strip()]
            if clean:
                lines.append("- **Durable facts:**")
                lines.extend(f"  - {item}" for item in clean)

    if not lines:
        return None
    return "## User Profile\n" + "\n".join(lines)


def build_dream_review_prompt(
    existing_profile: Optional[UserProfileData],
    memories: Sequence[Any],
) -> str:
    """Build the consolidation prompt for nightly/on-demand cross-session Dream Review."""
    existing_json = (
        existing_profile.model_dump_json(indent=2)
        if existing_profile is not None
        else "{}"
    )
    mem_lines: list[str] = []
    for rec in memories:
        mid = str(getattr(rec, "id", ""))
        cat = str(getattr(rec, "category", "general"))
        imp = getattr(rec, "importance", 1.0)
        content = str(getattr(rec, "content", "") or "").strip()
        if mid and content:
            mem_lines.append(f"- id={mid} | category={cat} | importance={imp} | {content}")

    return (
        "You are a memory consolidation assistant performing a Dream Review across "
        "a user's long-term memories.\n\n"
        "Tasks:\n"
        "1. Produce an updated structured `profile` capturing the user's durable identity.\n"
        "2. Identify `merge_groups`: lists of 2+ memory IDs that express duplicate or "
        "overlapping facts and should be consolidated into a single record.\n"
        "3. Identify `delete_ids`: memory IDs that are clearly obsolete or contradicted "
        "by newer higher-importance facts.\n\n"
        "Respond with ONLY valid JSON matching this schema:\n"
        "{\n"
        '  "profile": {\n'
        '    "summary": "concise 1-2 sentence overview",\n'
        '    "role": "user role or occupation if known",\n'
        '    "working_style": "communication and workflow preferences",\n'
        '    "interests": ["topic1", "topic2"],\n'
        '    "durable_facts": ["fact1", "fact2"]\n'
        "  },\n"
        '  "merge_groups": [["uuid1", "uuid2"]],\n'
        '  "delete_ids": ["uuid3"]\n'
        "}\n\n"
        f"Existing profile:\n{existing_json}\n\n"
        "Memories:\n" + "\n".join(mem_lines)
    )


def parse_dream_review_json(
    raw_text: str,
) -> tuple[Optional[UserProfileData], list[list[str]], list[str]]:
    """Parse LLM JSON output (tolerating Markdown fences) into profile, merge groups, and deletes."""
    text = (raw_text or "").strip()
    if not text:
        return None, [], []
    match = _CODE_FENCE_RE.search(text)
    if match:
        text = match.group(1).strip()
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            text = text[start : end + 1]
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        return None, [], []
    if not isinstance(payload, Mapping):
        return None, [], []

    profile = coerce_user_profile(payload.get("profile"))

    merge_groups: list[list[str]] = []
    raw_groups = payload.get("merge_groups")
    if isinstance(raw_groups, list):
        for grp in raw_groups:
            if isinstance(grp, list):
                cleaned = [str(x).strip() for x in grp if str(x).strip()]
                if len(cleaned) >= 2:
                    merge_groups.append(cleaned)

    delete_ids: list[str] = []
    raw_deletes = payload.get("delete_ids")
    if isinstance(raw_deletes, list):
        delete_ids = [str(x).strip() for x in raw_deletes if str(x).strip()]

    return profile, merge_groups, delete_ids


__all__ = [
    "USER_PROFILE_CATEGORY",
    "UserProfileData",
    "build_dream_review_prompt",
    "coerce_user_profile",
    "parse_dream_review_json",
    "render_user_profile",
]
