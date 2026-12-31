
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional

from aiohttp import web

import webbrowser

from . import update

from . import __version__
from .manager import ApiError, DeviceManager

log = logging.getLogger("cuktech.server")

DEFAULT_PORT = 8765

API_HELP = {
    "name": "Cuktech Widget local API",
    "version": __version__,
    "notes": [
        "Chỉ lắng nghe 127.0.0.1; phản hồi dạng JSON (trừ / và /static/*).",
        "Thao tác ghi trả 409 khi thiết bị chưa sẵn sàng.",
    ],
    "endpoints": [
        "GET  /api/help",
        "GET  /api/health",
        "GET  /api/state                      # mọi thiết bị + trạng thái đăng nhập",
        "GET  /api/devices",
        "POST /api/devices                    # thêm thủ công {name?, mac, token, ble_key?, model?, did?}",
        "GET  /api/devices/{id}",
        "PATCH /api/devices/{id}              # {name}",
        "DELETE /api/devices/{id}",
        "POST /api/devices/{id}/connect",
        "POST /api/devices/{id}/disconnect",
        "POST /api/devices/{id}/reconnect",
        "POST /api/devices/{id}/ports/{port}  # {on: true|false} ; port = c1|c2|c3|a",
        "POST /api/devices/{id}/ports/{port}/countdown  # {minutes: 0~1440}",
        "POST /api/devices/{id}/props/{piid}  # {value: int} (xem manager.WRITABLE_PIIDS)",
        "POST /api/devices/{id}/mode          # {mode: ai|digital|single|balance hoặc 1~4}",
        "POST /api/devices/{id}/settings      # {scene?, screen_timeout?, language?, usb_a_low_current?, idle_screen?, orientation_lock?}",
        "POST /api/devices/{id}/guard         # cấu hình chống quá áp {enabled?, strict?, ports?: [c1,c2,c3,a], voltage? (5~20V), current? (0.05~5A), hold? (0.5~30s)}",
        "POST /api/devices/{id}/guard/simulate  # chỉ --demo: giả lập số đo {port, voltage?, current?, seconds?}",
        "GET  /api/devices/{id}/guard/log       # lịch sử ngắt (?limit=50, mới trước)",
        "POST /api/devices/{id}/auto_stop     # tự dừng khi đầy {enabled?, minutes? (0.05~720), voltage? (5~20V), ports? [c1,c2,c3,a]}",
        "POST /api/login/start                # {mode?: qr|browser}",
        "GET  /api/login/status",
        "POST /api/login/pick                 # {did}",
        "POST /api/login/cancel",
        "GET  /api/ui",
        "POST /api/ui                         # {always_on_top?, auto_start?, background?, dock_ball?, ball_pos?}",
        "POST /api/system/radio-reset",
    ],
}


def _json(data: Any, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, dumps=lambda d: json.dumps(d, ensure_ascii=False))


@web.middleware
async def _middleware(request: web.Request, handler):

    remote = request.remote or ""
    if remote not in ("127.0.0.1", "::1", "localhost"):
        return _json({"ok": False, "error": "Chỉ cho phép truy cập từ máy này"}, status=403)
    host = (request.headers.get("Host") or "").split(":")[0].lower()
    if host not in ("127.0.0.1", "localhost", "[::1]"):
        return _json({"ok": False, "error": "Host không được phép"}, status=403)
    origin = request.headers.get("Origin")
    if origin and request.method not in ("GET", "HEAD", "OPTIONS"):
        allowed = {f"http://127.0.0.1:{request.url.port}", f"http://localhost:{request.url.port}"}
        if origin.rstrip("/") not in allowed:
            return _json({"ok": False, "error": "Origin không được phép (đã chặn yêu cầu chéo trang)"}, status=403)
    try:
        resp = await handler(request)
        return resp
    except ApiError as exc:
        return _json({"ok": False, "error": exc.message, "status": exc.status}, status=exc.status)
    except web.HTTPException as exc:
        if request.path.startswith("/api"):
            return _json({"ok": False, "error": exc.reason or str(exc), "status": exc.status}, status=exc.status)
        raise
    except Exception as exc:  # noqa: BLE001
        log.exception("Lỗi API chưa xử lý %s %s", request.method, request.path)
        return _json({"ok": False, "error": f"Lỗi máy chủ:{exc}", "status": 500}, status=500)


async def _read_json(request: web.Request, required: bool = False) -> dict:
    raw = await request.text()
    if not raw.strip():
        if required:
            raise ApiError("Nội dung yêu cầu không được trống (cần JSON)")
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ApiError(f"Nội dung yêu cầu không phải JSON hợp lệ:{exc}") from None
    if not isinstance(data, dict):
        raise ApiError("Nội dung yêu cầu phải là đối tượng JSON")
    return data


_WE_CACHE: dict = {"t": 0.0, "cfg": None}
_WP_META_CACHE: dict = {"t": 0.0, "meta": None}
_MIME = {".mp4": "video/mp4", ".webm": "video/webm", ".m4v": "video/mp4", ".mov": "video/quicktime",
         ".gif": "image/gif", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
         ".bmp": "image/bmp", ".webp": "image/webp"}


def _steam_libraries() -> list[Path]:

    libs: list[Path] = []
    steam: Optional[Path] = None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            sp = winreg.QueryValueEx(k, "SteamPath")[0]
        if sp:
            steam = Path(sp)
    except Exception:  # noqa: BLE001
        steam = None
    if steam:
        libs.append(steam)
        try:
            import re
            txt = (steam / "steamapps" / "libraryfolders.vdf").read_text(encoding="utf-8", errors="replace")
            for m in re.finditer(r'"path"\s+"([^"]+)"', txt):
                p = Path(m.group(1).replace("\\\\", "\\"))
                if p not in libs:
                    libs.append(p)
        except Exception:  # noqa: BLE001
            pass
    for guess in (Path(r"C:\Program Files (x86)\Steam"), Path(r"C:\Program Files\Steam")):
        if guess not in libs and guess.is_dir():
            libs.append(guess)
    return libs


def _we_config_file() -> Optional[Path]:
    now = time.monotonic()
    if _WE_CACHE["cfg"] is not None and now - _WE_CACHE["t"] < 8.0:
        return _WE_CACHE["cfg"]  # type: ignore[return-value]
    found: Optional[Path] = None
    for lib in _steam_libraries():
        cand = lib / "steamapps" / "common" / "wallpaper_engine" / "config.json"
        if cand.is_file():
            found = cand
            break
    _WE_CACHE.update(t=now, cfg=found)
    return found


def _we_running() -> bool:

    try:
        import ctypes
        from ctypes import wintypes

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                        ("th32ProcessID", wintypes.DWORD),
                        ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", wintypes.DWORD),
                        ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                        ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                        ("szExeFile", wintypes.WCHAR * 260)]

        k = ctypes.windll.kernel32
        snap = k.CreateToolhelp32Snapshot(0x2, 0)
        if not snap or snap == ctypes.c_void_p(-1).value:
            return False
        try:
            pe = PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            if not k.Process32FirstW(snap, ctypes.byref(pe)):
                return False
            while True:
                if pe.szExeFile.lower() in ("wallpaper64.exe", "wallpaper32.exe"):
                    return True
                if not k.Process32NextW(snap, ctypes.byref(pe)):
                    break
        finally:
            k.CloseHandle(snap)
    except Exception:  # noqa: BLE001
        pass
    return False


_SHELL_CLASSES = ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
                  "Windows.UI.Core.CoreWindow", "ApplicationManager_DesktopShellWindow",
                  "SysShadow", "ForegroundStaging", "TaskListThumbnailWnd")


def _window_pid(hwnd: int) -> int:
    try:
        import ctypes
        from ctypes import wintypes
        pid = wintypes.DWORD(0)
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)
    except Exception:  # noqa: BLE001
        return 0


def _window_is_full_or_max(hwnd: int) -> bool:

    try:
        import ctypes
        from ctypes import wintypes

        u = ctypes.windll.user32
        if u.IsZoomed(hwnd):
            return True

        class RECT(ctypes.Structure):
            _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                        ("right", wintypes.LONG), ("bottom", wintypes.LONG)]

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT), ("rcWork", RECT),
                        ("dwFlags", wintypes.DWORD)]

        hmon = u.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
        if not hmon:
            return False
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if not u.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            return False
        wr = RECT()
        if not u.GetWindowRect(hwnd, ctypes.byref(wr)):
            return False
        rw = mi.rcWork
        if (wr.left <= rw.left and wr.top <= rw.top
                and wr.right >= rw.right and wr.bottom >= rw.bottom):
            return True
        rc = mi.rcMonitor
        return (wr.left <= rc.left and wr.top <= rc.top
                and wr.right >= rc.right and wr.bottom >= rc.bottom)
    except Exception:  # noqa: BLE001
        return False


def _app_window_below_ours() -> int:

    try:
        import ctypes
        from ctypes import wintypes

        u = ctypes.windll.user32
        me = os.getpid()
        found: list[int] = []
        try:
            dwm = ctypes.windll.dwmapi
        except Exception:  # noqa: BLE001
            dwm = None

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _cb(hwnd, _lp):
            try:
                if not u.IsWindowVisible(hwnd):
                    return True
                if _window_pid(hwnd) in (0, me):
                    return True
                ex = u.GetWindowLongW(hwnd, -20)
                if ex & 0x00000080:  # WS_EX_TOOLWINDOW
                    return True
                cls = ctypes.create_unicode_buffer(128)
                u.GetClassNameW(hwnd, cls, 128)
                if cls.value in _SHELL_CLASSES:
                    return True
                if dwm is not None:
                    cloaked = ctypes.c_int(0)
                    if dwm.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked),
                                                 ctypes.sizeof(cloaked)) == 0 and cloaked.value:
                        return True
                r = wintypes.RECT()
                if not u.GetWindowRect(hwnd, ctypes.byref(r)):
                    return True
                w, h = r.right - r.left, r.bottom - r.top
                if w < 120 or h < 80:
                    return True
                title = ctypes.create_unicode_buffer(256)
                u.GetWindowTextW(hwnd, title, 256)
                if not title.value and (w < 320 or h < 220):
                    return True
                found.append(int(hwnd))
                return False
            except Exception:  # noqa: BLE001
                return True

        u.EnumWindows(_cb, 0)
        return found[0] if found else 0
    except Exception:  # noqa: BLE001
        return 0


def _is_fullscreen_app() -> bool:

    try:
        import ctypes

        q = ctypes.c_int(5)
        if ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(q)) == 0 and q.value in (2, 3):
            return True
        u = ctypes.windll.user32
        hwnd = u.GetForegroundWindow()
        if hwnd and _window_pid(hwnd) == os.getpid():
            hwnd = _app_window_below_ours()
        if not hwnd:
            return False
        buf = ctypes.create_unicode_buffer(128)
        u.GetClassNameW(hwnd, buf, 128)
        if buf.value in _SHELL_CLASSES:
            return False
        return _window_is_full_or_max(hwnd)
    except Exception:  # noqa: BLE001
        return False


def _we_current() -> Optional[dict]:

    cfg = _we_config_file()
    if not cfg:
        return None
    try:
        data = json.loads(cfg.read_text(encoding="utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        return None
    root = data.get("long") if isinstance(data.get("long"), dict) else data
    gen = root.get("general") if isinstance(root, dict) else None
    if not isinstance(gen, dict):
        return None
    sel = (gen.get("wallpaperconfig") or {}).get("selectedwallpapers") or {}
    entry = sel.get("Monitor0") if isinstance(sel, dict) else None
    if not isinstance(entry, dict) and isinstance(sel, dict) and sel:
        entry = next((v for v in sel.values() if isinstance(v, dict)), None)
    if not isinstance(entry, dict):
        return None
    raw = entry.get("file")
    if not raw:
        return None
    p = Path(str(raw))
    if not p.is_file():
        alt = cfg.parent / str(raw)
        if alt.is_file():
            p = alt
        else:
            return None
    proj: dict = {}
    try:
        pj = p.parent / "project.json"
        if pj.is_file():
            proj = json.loads(pj.read_text(encoding="utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        proj = {}
    ptype = str(proj.get("type") or "").lower()
    suffix = p.suffix.lower()
    if suffix in (".mp4", ".webm", ".m4v", ".mov") or ptype == "video":
        kind, media = "video", p
    else:
        pv: Optional[Path] = None
        prev = proj.get("preview")
        if prev:
            cand = p.parent / str(prev)
            if cand.is_file():
                pv = cand
        if pv is None:
            for name in ("preview.gif", "preview.jpg", "preview.png", "preview.jpeg", "preview.webp"):
                cand = p.parent / name
                if cand.is_file():
                    pv = cand
                    break
        if pv is None:
            return None
        kind, media = "image", pv
    try:
        st = media.stat()
    except OSError:
        return None
    ver = hashlib.md5(str(media).encode("utf-8", "ignore")).hexdigest()[:8]
    return {"kind": kind, "path": media, "mime": _MIME.get(media.suffix.lower(), "application/octet-stream"),
            "title": str(proj.get("title") or media.stem), "ver": f"{st.st_mtime_ns}-{st.st_size}-{ver}"}


def _system_wallpaper() -> Optional[dict]:

    cands = [Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Themes" / "TranscodedWallpaper"]
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\Desktop") as k:
            val, _ = winreg.QueryValueEx(k, "WallPaper")
        if val:
            cands.append(Path(val))
    except Exception:  # noqa: BLE001
        pass
    for p in cands:
        try:
            if p.is_file() and p.stat().st_size > 1024:
                st = p.stat()
                return {"kind": "image", "path": p, "mime": "image/jpeg", "title": "Hình nền Windows",
                        "ver": f"{st.st_mtime_ns}-{st.st_size}"}
        except OSError:
            continue
    return None


def _wallpaper_meta() -> dict:

    now = time.monotonic()
    cached = _WP_META_CACHE.get("meta")
    if cached is not None and now - _WP_META_CACHE["t"] < 1.0:
        return cached
    fs = _is_fullscreen_app()
    item = None
    src = ""
    if not fs and _we_running():
        item = _we_current()
        if item:
            src = "we"
    if item is None:
        item = _system_wallpaper()
        if item:
            src = "system"
    if item:
        meta = {"source": src, "kind": item["kind"], "mime": item["mime"], "title": item["title"],
                "url": f"/api/wallpaper?src={src}&v={item['ver']}"}
    else:
        meta = {"source": "none", "kind": "none", "mime": "", "title": "", "url": ""}
    meta["fullscreen"] = fs
    _WP_META_CACHE.update(t=now, meta=meta)
    return meta


def create_app(manager: DeviceManager, web_dir: Path, demo: bool = False) -> web.Application:
    app = web.Application(middlewares=[_middleware])
    web_dir = Path(web_dir)

    async def _call(fn, *args, **kwargs):

        return await asyncio.to_thread(fn, *args, **kwargs)


    async def index(request: web.Request):
        html = (web_dir / "index.html").read_text(encoding="utf-8")
        return web.Response(text=html, content_type="text/html", charset="utf-8")

    app.router.add_get("/", index)
    app.router.add_get("/index.html", index)
    app.router.add_static("/static", str(web_dir), show_index=False)


    async def health(request):
        return _json({"ok": True, "version": __version__, "demo": manager.demo,
                      "devices": len(manager.devices), "time": time.time()})

    async def help_api(request):
        return _json({"ok": True, **API_HELP})

    async def wallpaper_meta(request):
        return _json({"ok": True, **(await _call(_wallpaper_meta))})

    async def wallpaper(request):
        src = request.query.get("src", "")
        info = None
        if src == "we":
            info = await _call(_we_current)
        elif src == "system":
            info = await _call(_system_wallpaper)
        if not info:
            raise web.HTTPNotFound()
        headers = {"Content-Type": info["mime"], "Cache-Control": "no-store"}
        return web.FileResponse(info["path"], headers=headers)

    app.router.add_get("/api/help", help_api)
    app.router.add_get("/api/health", health)

    async def get_update(_request):
        res = await asyncio.get_running_loop().run_in_executor(None, update.check)
        return _json(res)

    async def open_update(_request):
        webbrowser.open(update.releases_url())
        return _json({"ok": True})

    app.router.add_get("/api/update", get_update)
    app.router.add_post("/api/update/open", open_update)
    app.router.add_get("/api/wallpaper", wallpaper)
    app.router.add_get("/api/wallpaper/meta", wallpaper_meta)


    async def state(request):
        data = await _call(manager.overview)
        return _json({"ok": True, **data})

    async def list_devices(request):
        data = await _call(manager.overview)
        return _json({"ok": True, "devices": data["devices"], "demo": data["demo"]})

    async def add_device(request):
        body = await _read_json(request, required=True)
        cfg = {k: body.get(k) for k in ("name", "model", "mac", "token", "ble_key", "did") if body.get(k)}
        if not cfg.get("mac") or not cfg.get("token"):
            raise ApiError("Cần ít nhất mac và token")
        dev_id = await _call(manager.add_device, cfg, True)
        return _json({"ok": True, "id": dev_id, "device": manager.snapshot(dev_id)}, status=201)

    app.router.add_get("/api/state", state)
    app.router.add_get("/api/devices", list_devices)
    app.router.add_post("/api/devices", add_device)

    async def _check_device(dev_id: str) -> None:
        if not any(d["id"] == dev_id for d in manager.devices):
            raise ApiError(f"Không có thiết bị:{dev_id}", 404)

    async def device_state(request):
        dev_id = request.match_info["id"]
        await _check_device(dev_id)
        return _json({"ok": True, "device": await _call(manager.snapshot, dev_id)})

    async def device_patch(request):
        dev_id = request.match_info["id"]
        body = await _read_json(request, required=True)
        if "name" in body:
            await _call(manager.rename_device, dev_id, body["name"])
        return _json({"ok": True, "device": await _call(manager.snapshot, dev_id)})

    async def device_delete(request):
        dev_id = request.match_info["id"]
        await _call(manager.remove_device, dev_id)
        return _json({"ok": True})

    async def device_connect(request):
        dev_id = request.match_info["id"]
        await _check_device(dev_id)
        if request.path.endswith("/reconnect"):
            snap = await _call(manager.reconnect, dev_id)
        else:
            snap = await _call(manager.connect, dev_id)
        return _json({"ok": True, "device": snap})

    async def device_disconnect(request):
        dev_id = request.match_info["id"]
        await _check_device(dev_id)
        snap = await _call(manager.disconnect, dev_id)
        return _json({"ok": True, "device": snap})

    app.router.add_get("/api/devices/{id}", device_state)
    app.router.add_patch("/api/devices/{id}", device_patch)
    app.router.add_delete("/api/devices/{id}", device_delete)
    app.router.add_post("/api/devices/{id}/connect", device_connect)
    app.router.add_post("/api/devices/{id}/reconnect", device_connect)
    app.router.add_post("/api/devices/{id}/disconnect", device_disconnect)


    async def set_port(request):
        dev_id = request.match_info["id"]
        port = request.match_info["port"]
        body = await _read_json(request, required=True)
        if "on" not in body or not isinstance(body["on"], bool):
            raise ApiError("Cần {\"on\": true|false}")
        snap = await _call(manager.set_port, dev_id, port, body["on"])
        return _json({"ok": True, "device": snap})

    async def set_countdown(request):
        dev_id = request.match_info["id"]
        port = request.match_info["port"]
        body = await _read_json(request, required=True)
        if "minutes" not in body or isinstance(body["minutes"], bool):
            raise ApiError("Cần {\"minutes\": số nguyên 0~1440}")
        snap = await _call(manager.set_countdown, dev_id, port, body["minutes"])
        return _json({"ok": True, "device": snap})

    async def set_prop(request):
        dev_id = request.match_info["id"]
        piid = request.match_info["piid"]
        body = await _read_json(request, required=True)
        if "value" not in body:
            raise ApiError("Cần {\"value\": số nguyên}")
        snap = await _call(manager.set_prop, dev_id, piid, body["value"])
        return _json({"ok": True, "device": snap})

    async def set_mode(request):
        dev_id = request.match_info["id"]
        body = await _read_json(request, required=True)
        if "mode" not in body:
            raise ApiError("Cần {\"mode\": ai|digital|single|balance hoặc 1~4}")
        snap = await _call(manager.set_mode, dev_id, body["mode"])
        return _json({"ok": True, "device": snap})

    async def set_settings(request):
        dev_id = request.match_info["id"]
        body = await _read_json(request, required=True)
        snap = await _call(manager.set_settings, dev_id, body)
        return _json({"ok": True, "device": snap})

    app.router.add_post("/api/devices/{id}/ports/{port}", set_port)
    app.router.add_post("/api/devices/{id}/ports/{port}/countdown", set_countdown)
    app.router.add_post("/api/devices/{id}/props/{piid}", set_prop)
    app.router.add_post("/api/devices/{id}/mode", set_mode)
    app.router.add_post("/api/devices/{id}/settings", set_settings)


    async def post_guard(request):
        dev_id = request.match_info["id"]
        body = await _read_json(request, required=True)
        snap = await _call(manager.update_guard, dev_id, body)
        return _json({"ok": True, "device": snap})

    async def post_guard_simulate(request):
        dev_id = request.match_info["id"]
        body = await _read_json(request, required=True)
        if "port" not in body:
            raise ApiError("Cần {\"port\": \"c1|c2|c3|a\"}")
        snap = await _call(
            manager.simulate_guard, dev_id, body.get("port"),
            body.get("voltage", 20.0), body.get("current", 0.0), body.get("seconds", 8.0),
        )
        return _json({"ok": True, "device": snap})

    async def get_guard_log(request):
        dev_id = request.match_info["id"]
        await _check_device(dev_id)
        raw = request.query.get("limit", "50")
        try:
            limit = int(raw)
        except (TypeError, ValueError):
            raise ApiError("limit phải là số nguyên") from None
        if not (1 <= limit <= 2000):
            raise ApiError("limit trong khoảng 1~2000")
        events = await _call(manager.guard_log, dev_id, limit)
        return _json({"ok": True, "device_id": dev_id, "count": len(events), "events": events})

    app.router.add_post("/api/devices/{id}/guard", post_guard)
    app.router.add_post("/api/devices/{id}/guard/simulate", post_guard_simulate)
    app.router.add_get("/api/devices/{id}/guard/log", get_guard_log)


    async def post_auto_stop(request):
        dev_id = request.match_info["id"]
        body = await _read_json(request, required=True)
        snap = await _call(manager.update_auto_stop, dev_id, body)
        return _json({"ok": True, "device": snap})

    app.router.add_post("/api/devices/{id}/auto_stop", post_auto_stop)


    async def login_start(request):
        body = await _read_json(request)
        st = await _call(manager.login_start, body.get("mode", "qr"))
        return _json({"ok": True, "login": st})

    async def login_status(request):
        st = await _call(manager.login_status)
        return _json({"ok": True, "login": st})

    async def login_pick(request):
        body = await _read_json(request, required=True)
        st = await _call(manager.login_pick, body.get("did", ""))
        return _json({"ok": True, "login": st})

    async def login_cancel(request):
        st = await _call(manager.login_cancel)
        return _json({"ok": True, "login": st})

    app.router.add_post("/api/login/start", login_start)
    app.router.add_get("/api/login/status", login_status)
    app.router.add_post("/api/login/pick", login_pick)
    app.router.add_post("/api/login/cancel", login_cancel)


    async def get_ui(request):
        return _json({"ok": True, "ui": dict(manager.ui)})

    async def post_ui(request):
        body = await _read_json(request, required=True)
        ui = await _call(manager.update_ui, body)
        return _json({"ok": True, "ui": ui})

    async def radio_reset(request):
        await _call(manager.radio_reset)
        return _json({"ok": True, "message": "Đang đặt lại Bluetooth (khoảng 6 giây)"})

    app.router.add_get("/api/ui", get_ui)
    app.router.add_post("/api/ui", post_ui)
    app.router.add_post("/api/system/radio-reset", radio_reset)

    return app


class ServerThread(threading.Thread):


    def __init__(self, manager: DeviceManager, web_dir: Path, host: str = "127.0.0.1",
                 port: int = DEFAULT_PORT):
        super().__init__(name="http-server", daemon=True)
        self.manager = manager
        self.web_dir = Path(web_dir)
        self.host = host
        self.port = int(port)
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._runner: Optional[web.AppRunner] = None
        self.ready = threading.Event()
        self.error: Optional[BaseException] = None

    def run(self) -> None:
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            app = create_app(self.manager, self.web_dir)
            self._runner = web.AppRunner(app, access_log=None)
            self.loop.run_until_complete(self._runner.setup())
            site = web.TCPSite(self._runner, self.host, self.port)
            self.loop.run_until_complete(site.start())
            log.info("Dịch vụ HTTP đã chạy: http://%s:%d", self.host, self.port)
        except Exception as exc:  # noqa: BLE001
            self.error = exc
            log.error("Dịch vụ HTTP không khởi động được: %s", exc)
            self.ready.set()
            return
        self.ready.set()
        try:
            self.loop.run_forever()
        finally:
            try:
                if self._runner is not None:
                    self.loop.run_until_complete(self._runner.cleanup())
            except Exception:  # noqa: BLE001
                pass
            self.loop.close()

    def stop(self) -> None:
        if self.loop is not None and self.loop.is_running():
            self.loop.call_soon_threadsafe(self.loop.stop)
