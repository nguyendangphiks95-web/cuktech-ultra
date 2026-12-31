
import os, re
import requests
from . import __version__

REPO = os.environ.get("CUKTECH_UPDATE_REPO", "nguyendangphiks95-web/cuktech-ultra")


def _ver(s):
    nums = [int(x) for x in re.findall(r"\d+", s or "")[:3]]
    return tuple(nums + [0] * (3 - len(nums)))


def releases_url():
    return f"https://github.com/{REPO}/releases/latest"


def check():
    out = {"ok": True, "current": __version__, "latest": None, "newer": False, "repo": REPO}
    try:
        # Theo chuyển hướng của trang releases/latest: không dính giới hạn lượt gọi của GitHub API
        r = requests.head(releases_url(), timeout=8, allow_redirects=False)
        tag = r.headers.get("Location", "").partition("/releases/tag/")[2]
    except requests.RequestException as exc:
        return {**out, "ok": False, "error": f"Không kiểm tra được: {type(exc).__name__}"}
    if not tag:
        return {**out, "ok": False, "error": "Không tìm thấy bản phát hành"}
    return {**out, "latest": tag, "newer": _ver(tag) > _ver(__version__)}
