"""Default to local input only. An input file never enables an external tool."""

from pathlib import Path

DEFAULT_CACHE = Path(".cache/trip-copilot")
DEFAULT_OUTPUT = Path("outputs")
FLIGGY_VERIFIED_NODE_MAJOR = 22

SOURCES = {
    "fliggy": {"flight", "rail", "hotel"},
    "tuniu": {"flight", "rail", "hotel"},
    "rollinggo": {"hotel"},
    "amap": {"drive"},
}


def channels(enabled: set[str]) -> dict[str, set[str]]:
    """An explicit subset never enables another paid capability."""
    result = {}
    for value in enabled:
        name, dot, capability = value.partition(".")
        if name not in SOURCES or (dot and (name == "amap" or capability not in SOURCES[name])):
            raise ValueError("provider 未列入只读白名单")
        result.setdefault(name, set()).update({capability} if dot else SOURCES[name])
    return result
