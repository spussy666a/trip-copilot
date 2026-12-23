"""Default to local input only. An input file never enables an external tool."""

from pathlib import Path

DEFAULT_CACHE = Path(".cache/trip-copilot")
DEFAULT_OUTPUT = Path("outputs")
