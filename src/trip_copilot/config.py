"""Default to local input only. An input file never enables an external tool."""

import os
import re
import sys
from pathlib import Path

DEFAULT_CACHE = Path(".cache/trip-copilot")
DEFAULT_OUTPUT = Path("outputs")
FLIGGY_VERIFIED_NODE_MAJOR = 22
FLIGGY_BUNDLE = Path("node_modules/@fly-ai/flyai-cli/dist/flyai-bundle.cjs")
_SECRET_NAMES = frozenset(
    {"FLYAI_API_KEY", "TUNIU_API_KEY", "TUNIU_ACCESS_TOKEN", "ROLLINGGO_API_KEY", "TRIP_AMAP_KEY"}
)

SOURCES = {
    "fliggy": {"flight", "rail", "hotel"},
    "tuniu": {"flight", "rail", "hotel"},
    "rollinggo": {"hotel"},
    "amap": {"drive"},
}


def _user_environment(name: str) -> str:
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                value, kind = winreg.QueryValueEx(key, name)
                if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and isinstance(value, str):
                    return value if name == "FLYAI_API_KEY" else value.strip()
                if name == "FLYAI_API_KEY":
                    raise InvalidFlyAIKey
        except InvalidFlyAIKey:
            raise
        except (ImportError, OSError, ValueError):
            pass
    return ""


def _in_checkout(path: Path) -> bool:
    return any((p / ".git").exists() or (p / ".git").is_symlink() for p in path.parents)


def _user_file(name: str) -> str | None:
    try:
        if sys.platform == "win32" and not os.environ.get("USERPROFILE"):
            return None
        profile = Path(os.environ.get("USERPROFILE") or Path.home())
        if not profile.is_absolute():
            return None
        folder = profile / ".trip-copilot"
        path = folder / "secrets.env"
        resolved = path.resolve(strict=True)
        if not resolved.is_file() or resolved != profile.resolve() / folder.name / path.name:
            return None
        # Reject a checkout used as HOME, including when running an installed wheel.
        if _in_checkout(resolved):
            return None
        flyai = name == "FLYAI_API_KEY"
        with resolved.open(
            encoding="utf-8-sig",
            newline="\n" if flyai else None,
            errors="surrogateescape" if flyai else "strict",
        ) as stream:
            for line in stream:
                key, sep, value = line.partition("=")
                if sep and key.strip() == name:
                    if flyai:
                        following = next(stream, "").strip()
                        if following and not following.startswith("#") and "=" not in following:
                            raise InvalidFlyAIKey
                        return value.removesuffix("\r\n").removesuffix("\n")
                    if value.strip():
                        return value.strip()
    except InvalidFlyAIKey:
        raise
    except (OSError, UnicodeError, ValueError, RuntimeError):
        pass
    return None


class InvalidFlyAIKey(ValueError):
    def __init__(self):
        super().__init__("FLYAI_API_KEY 格式无效，调用 0 次")


def validate_flyai(value: str | None) -> str | None:
    if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[!-~]+", value)):
        raise InvalidFlyAIKey
    return value


def secret(name: str) -> str | None:
    """Read only the requested credential, with no expansion or persistent state."""
    if name not in _SECRET_NAMES:
        raise ValueError("不支持的凭据名称")
    if name == "FLYAI_API_KEY":
        return validate_flyai(os.environ.get(name) or _user_environment(name) or _user_file(name))
    return os.environ.get(name, "").strip() or _user_environment(name) or _user_file(name)


def channels(enabled: set[str]) -> dict[str, set[str]]:
    """An explicit subset never enables another paid capability."""
    result = {}
    for value in enabled:
        name, dot, capability = value.partition(".")
        if name not in SOURCES or (dot and (name == "amap" or capability not in SOURCES[name])):
            raise ValueError("provider 未列入只读白名单")
        result.setdefault(name, set()).update({capability} if dot else SOURCES[name])
    return result
