"""App version and update source.

The CI build writes app/_build_info.py with the real version and GitHub repo,
so nothing here needs manual editing.
"""
try:
    from ._build_info import VERSION, GITHUB_REPO  # type: ignore
except Exception:  # running from source
    VERSION = "dev"
    GITHUB_REPO = ""

APP_NAME = "SalsabeelDownloader"
APP_TITLE = "سلسبيل داونلودر"


def parse_version(v: str) -> tuple:
    v = (v or "").strip().lstrip("vV")
    parts = []
    for p in v.split("."):
        num = "".join(ch for ch in p if ch.isdigit())
        parts.append(int(num) if num else 0)
    return tuple(parts) or (0,)


def is_newer(remote: str, local: str) -> bool:
    if local == "dev":
        return False
    return parse_version(remote) > parse_version(local)
