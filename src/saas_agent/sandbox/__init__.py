"""SaaS Sandbox subsystem backed by Google ADK BaseEnvironment & EnvironmentToolset."""

from saas_agent.sandbox.backends import (
    SandboxBackendAdapter,
    SaasE2BEnvironment,
    SaasLocalEnvironment,
    register_sandbox_backend,
)
from saas_agent.sandbox.environment import SaasManagedEnvironment
from saas_agent.sandbox.manager import (
    SandboxManager,
    SandboxRuntimeBinding,
    bind_sandbox_runtime,
    get_current_sandbox_runtime,
)
from saas_agent.sandbox.command_safety import classify_command_safety, safe_regex
from saas_agent.sandbox.policy import SandboxSecurityPolicy, resolve_sandbox_policy

__all__ = [
    "SaasE2BEnvironment",
    "SaasLocalEnvironment",
    "SaasManagedEnvironment",
    "SandboxBackendAdapter",
    "SandboxManager",
    "SandboxRuntimeBinding",
    "SandboxSecurityPolicy",
    "bind_sandbox_runtime",
    "classify_command_safety",
    "get_current_sandbox_runtime",
    "register_sandbox_backend",
    "resolve_sandbox_policy",
    "safe_regex",
]
