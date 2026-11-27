"""Provider registry. Adding Hermes/OpenCode = one more AgentProvider subclass here."""

from .claude import ClaudeCodeProvider
from .codex import CodexProvider

PROVIDERS = {"claude": ClaudeCodeProvider, "codex": CodexProvider}

# Keys each provider's MCP renderer models; anything else in a native entry is preserved untouched.
MCP_MODELED = {
    "claude": {"type", "command", "args", "env", "url", "headers", "oauth"},
    "codex": {"command", "args", "env", "env_vars", "cwd", "url", "http_headers", "env_http_headers",
              "bearer_token_env_var", "startup_timeout_sec", "tool_timeout_sec", "enabled_tools", "disabled_tools"},
}


def get(provider_id, env=None):
    return PROVIDERS[provider_id](env)


def all_providers(env=None):
    return [cls(env) for cls in PROVIDERS.values()]
