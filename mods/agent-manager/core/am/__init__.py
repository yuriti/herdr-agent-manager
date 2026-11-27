"""Herdr Agent Manager core: registry, scopes, provider adapters, reconciliation.

Standard library only. Every command prints JSON; secrets never leave native configs.
"""

SCHEMA = 1
KINDS = ("mcp", "skills", "agents", "hooks", "rules", "plugins", "permissions", "profiles")
COMPONENT_KINDS = ("mcp", "skills", "agents", "hooks", "rules", "plugins", "permissions")
