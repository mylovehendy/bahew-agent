"""Internal sub-modules backing `saas_agent.agent_runtime.runner_adapter`.

External callers and tests should continue importing `ADKRunnerAdapter` and
helpers from `saas_agent.agent_runtime.runner_adapter`.
"""

from __future__ import annotations

import sys
from typing import Any

from saas_agent.agent_runtime import model_router as _model_router

_DEFAULT_RESOLVE_ADK_MODEL = _model_router.resolve_adk_model


def resolve_adk_model_compat(**kwargs: Any) -> Any:
    """Resolve an ADK model while honoring monkeypatches on `runner_adapter.resolve_adk_model`.

    Some tests patch `saas_agent.agent_runtime.runner_adapter.resolve_adk_model`
    and/or `saas_agent.agent_runtime.model_router.resolve_adk_model`. Checking
    the facade module keeps both patch seams working without circular imports.
    """
    ra_mod = sys.modules.get("saas_agent.agent_runtime.runner_adapter")
    if ra_mod is not None:
        ra_fn = getattr(ra_mod, "resolve_adk_model", None)
        if ra_fn is not None and ra_fn is not _DEFAULT_RESOLVE_ADK_MODEL:
            return ra_fn(**kwargs)
    return _model_router.resolve_adk_model(**kwargs)
