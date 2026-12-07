"""Shared mobile shell timeout contract, in seconds.

The MCP-to-HTTP client waits up to 120 seconds; leave time for the bridge
and transport to return a result after the bounded ADB operation.
"""

DEFAULT_SHELL_TIMEOUT = 15
MAX_SHELL_TIMEOUT = 90


def valid_shell_timeout(value: object) -> bool:
    """Accept only integer seconds within the transport budget (not bools)."""
    return type(value) is int and 1 <= value <= MAX_SHELL_TIMEOUT
