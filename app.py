
from __future__ import annotations

import argparse
import ctypes
import json
import logging
import logging.handlers
import os
import sys
import threading
import time
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent


FROZEN = bool(getattr(sys, "frozen", False))
RES = Path(getattr(sys, "_MEIPASS", ROOT)) if FROZEN else ROOT
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import __version__, winutil  # noqa: E402
from backend.background import BackgroundApp, run_ui  # noqa: E402
from backend.dock import BALL_CENTER_FROM_BOTTOM, BALL_SIZE, DockController  # noqa: E402
from backend.manager import DeviceManager  # noqa: E402
from backend.server import DEFAULT_PORT, ServerThread  # noqa: E402

WINDOW_TITLE = "CUKTECH 10 GaN Charger Ultra 120W - By Phi"
WIN_W, WIN_H = 366, 524
MUTEX_NAME = "Local\\CuktechWidgetSingleton_v1"
APP_DIR_NAME = "CuktechWidget"


def default_home() -> Path:

    env = os.environ.get("CUKTECH_WIDGET_HOME")
    if env:
        return Path(env)
    if FROZEN:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / APP_DIR_NAME
    return ROOT

log = logging.getLogger("cuktech.app")

_user32 = ctypes.windll.user32 if sys.platform == "win32" else None


# ----------------------------------------------------------------------

# ----------------------------------------------------------------------
def setup_logging(home: Path) -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s")
    try:
        fh = logging.handlers.RotatingFileHandler(home / "app.log", maxBytes=1_000_000,
                                                  backupCount=2, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except Exception:  # noqa: BLE001
        pass
    if sys.stderr is not None:
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root.addHandler(sh)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="CUKTECH 10 Ultra")
    p.add_argument("--widget", action="store_true", help="mở cửa sổ nhỏ nổi trên màn hình")
    p.add_argument("--demo", action="store_true", help="Chế độ demo: dữ liệu giả, không dùng Bluetooth")
    p.add_argument("--port", type=int, default=None, help="Cổng API cục bộ (mặc định 8765)")
    p.add_argument("--autostart", action="store_true", help="Tự khởi động: chạy ẩn xuống khay")
    p.add_argument("--server-only", action="store_true", help="Chỉ chạy HTTP API cục bộ, không tạo cửa sổ")
    p.add_argument("--no-tray", action="store_true", help="Không tạo biểu tượng khay hệ thống")
    p.add_argument("--no-transparent", action="store_true", help="Tắt bo góc trong suốt (để gỡ lỗi)")
    p.add_argument("--ui", action="store_true", help=argparse.SUPPRESS)
    return p.parse_args()


# ----------------------------------------------------------------------

# ----------------------------------------------------------------------
def work_area() -> tuple[int, int, int, int]:
    class RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                    ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    r = RECT()
    try:
        if ctypes.windll.user32.SystemParametersInfoW(48, 0, ctypes.byref(r), 0):
            return r.left, r.top, r.right, r.bottom
    except Exception:  # noqa: BLE001
        pass
    return 0, 0, 1920, 1080


def find_window(title: str = WINDOW_TITLE) -> int:
    try:
        return int(_user32.FindWindowW(None, title) or 0)
    except Exception:  # noqa: BLE001
        return 0


def show_hwnd(hwnd: int) -> None:
    SW_RESTORE = 9
    try:
        _user32.ShowWindow(hwnd, SW_RESTORE)
        _user32.SetForegroundWindow(hwnd)
    except Exception:  # noqa: BLE001
        pass


def hide_hwnd(hwnd: int) -> None:
    SW_HIDE = 0
    try:
        _user32.ShowWindow(hwnd, SW_HIDE)
    except Exception:  # noqa: BLE001
        pass


def set_topmost_now(hwnd: int, on: bool) -> bool:

    if _user32 is None or not hwnd:
        return False
    SWP_NOMOVE, SWP_NOSIZE, SWP_NOACTIVATE = 0x0002, 0x0001, 0x0010
    insert_after = -1 if on else -2
    try:
        ok = _user32.SetWindowPos(
            ctypes.c_void_p(hwnd), ctypes.c_void_p(insert_after),
            0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
        return bool(ok)
    except Exception as exc:  # noqa: BLE001
        log.warning("SetWindowPos đổi ghim thất bại: %s", exc)
        return False


def _give_back_foreground(prev_hwnd: int, my_pid: int, timeout: float = 12.0, window: float = 3.0) -> None:

    t0 = time.monotonic()
    first: Optional[float] = None
    n = 0
    try:
        while time.monotonic() - t0 < timeout:
            time.sleep(0.12)
            if _user32 is None:
                return
            fg = _user32.GetForegroundWindow()
            if not fg:
                continue
            pid = ctypes.c_ulong(0)
            _user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
            if pid.value != my_pid:
                if first is not None and n and time.monotonic() - first > 0.8:
                    return
                continue
            now = time.monotonic()
            if first is None:
                first = now
            if now - first > window:
                if n:
                    log.info("Kết thúc trả tiêu điểm khi khởi động (%d lần)", n)
                return
            if not prev_hwnd or not _user32.IsWindow(prev_hwnd) or _user32.IsIconic(prev_hwnd):
                return
            ok = bool(_user32.SetForegroundWindow(prev_hwnd))
            n += 1
            log.info("Đã trả tiêu điểm cho cửa sổ cũ hwnd=%s ok=%s (#%d)", prev_hwnd, ok, n)
    except Exception as exc:  # noqa: BLE001
        log.debug("Trả tiêu điểm thất bại: %s", exc)


def msgbox(text: str, title: str = WINDOW_TITLE, error: bool = False) -> None:
    try:
        _user32.MessageBoxW(None, text, title, 0x10 if error else 0x40)
    except Exception:  # noqa: BLE001
        print(text)


def fmt_gap(seconds: float) -> str:

    sec = max(0, int(seconds))
    if sec < 60:
        return f"{sec} giây"
    if sec < 3600:
        return f"{sec // 60} phút"
    if sec < 86400:
        return f"{sec / 3600:.1f} giờ"
    return f"{sec / 86400:.1f} ngày"


# ----------------------------------------------------------------------

# ----------------------------------------------------------------------
class Tray:
    def __init__(self, app: "WidgetApp"):
        import pystray
        from PIL import Image
        self._pystray = pystray
        self.app = app
        self.image = Image.open(RES / "assets" / "icon.png").resize((64, 64), Image.LANCZOS)
        menu = pystray.Menu(
            pystray.MenuItem("Hiện bảng / Show", self._show, default=True),
            pystray.MenuItem("Luôn trên cùng / Always on top", self._toggle_pin,
                             checked=lambda item: bool(self.app.manager.ui.get("always_on_top", True))),
            pystray.MenuItem("Kết nối lại / Reconnect", self._reconnect),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Thoát / Quit", self._quit),
        )
        self.icon = pystray.Icon("cuktech-widget", self.image, f"{WINDOW_TITLE} ({__version__})", menu)
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self.icon.run, name="tray", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        try:
            self.icon.stop()
        except Exception:  # noqa: BLE001
            pass

    def _show(self, icon=None, item=None) -> None:
        self.app.show_window()

    def _toggle_pin(self, icon=None, item=None) -> None:
        try:
            cur = bool(self.app.manager.ui.get("always_on_top", True))
            self.app.manager.update_ui({"always_on_top": not cur})
        except Exception as exc:  # noqa: BLE001
            log.warning("Đổi ghim từ khay thất bại: %s", exc)

    def _reconnect(self, icon=None, item=None) -> None:
        try:
            devs = self.app.manager.devices
            if not devs:
                return
            active = self.app.manager.sessions and next(iter(self.app.manager.sessions), None)
            dev_id = active or devs[0]["id"]
            threading.Thread(target=self.app.manager.reconnect, args=(dev_id,), daemon=True).start()
        except Exception as exc:  # noqa: BLE001
            log.warning("Kết nối lại từ khay thất bại: %s", exc)

    def notify(self, title: str, message: str) -> None:

        try:
            self.icon.notify(str(message), str(title))
            log.info("Thông báo khay: [%s] %s", title, message)
        except Exception as exc:  # noqa: BLE001
            log.warning("Thông báo khay thất bại: %s", exc)

    def _quit(self, icon=None, item=None) -> None:

        threading.Thread(target=self.app.quit, name="tray-quit", daemon=True).start()


# ----------------------------------------------------------------------

# ----------------------------------------------------------------------
class JsApi:
    def __init__(self, app: "WidgetApp"):
        self._app = app

    def quit(self) -> bool:

        threading.Thread(target=self._app.quit, name="ui-quit", daemon=True).start()
        return True

    def minimize(self) -> bool:
        try:
            if self._app.manager.ui.get("dock_ball", True) and self._app.dock is not None:
                self._app.dock.collapse_now()
            else:
                self._app.window.minimize()
        except Exception as exc:  # noqa: BLE001
            log.warning("Thu nhỏ thất bại: %s", exc)
        return True

    def set_hold(self, hold: bool = False) -> bool:

        try:
            if self._app.dock is not None:
                self._app.dock.set_hold(bool(hold))
        except Exception as exc:  # noqa: BLE001
            log.debug("set_hold lỗi: %s", exc)
        return True

    def pin_panel(self) -> bool:

        try:
            if self._app.dock is not None:
                self._app.dock.pin_current()
        except Exception as exc:  # noqa: BLE001
            log.debug("pin_panel lỗi: %s", exc)
        return True

    def begin_panel_drag(self) -> bool:

        try:
            log.info("Trang yêu cầu kéo bảng")
            if self._app.dock is not None:
                return bool(self._app.dock.begin_panel_drag())
        except Exception as exc:  # noqa: BLE001
            log.warning("Bắt đầu kéo bảng thất bại: %s", exc)
        return False

    def ball_press(self) -> bool:

        try:
            if self._app.dock is not None:
                return bool(self._app.dock.begin_ball_press())
        except Exception as exc:  # noqa: BLE001
            log.warning("Xử lý nhấn bong bóng lỗi: %s", exc)
        return False

    def version(self) -> str:
        return __version__

    def jslog(self, msg: str = "") -> bool:

        try:
            log.info("page: %s", str(msg)[:200])
        except Exception:  # noqa: BLE001
            pass
        return True


# ----------------------------------------------------------------------

# ----------------------------------------------------------------------
class WidgetApp:
    def __init__(self, manager: DeviceManager, port: int, start_hidden: bool,
                 use_tray: bool, transparent: bool = True):
        self.manager = manager
        self.port = port
        self.start_hidden = start_hidden and use_tray
        self.use_tray = use_tray
        self.transparent = transparent
        self.window = None
        self.tray: Tray | None = None
        self._quitting = False
        self._confirming = False
        self._quit_lock = threading.Lock()
        self._last_top: bool | None = None
        self._watch_stop = threading.Event()
        self._page_loaded = threading.Event()
        self._ico = str(RES / "assets" / "icon.ico")
        self.dock = DockController(
            WINDOW_TITLE, lambda: dict(self.manager.ui), js_eval=self._eval_js,
            on_ball_pos=lambda pos: self.manager.update_ui({"ball_pos": pos}),
        )

        self.manager.on_ui_changed = self._on_ui_changed


    def _on_loaded(self) -> None:
        self._page_loaded.set()

    def _eval_js(self, script: str):
        if not self._page_loaded.is_set() or self.window is None:
            return None
        return self.window.evaluate_js(script)


    def _create_window(self):
        import webview

        ui = self.manager.ui
        dock_on = bool(ui.get("dock_ball", True))
        left, top, right, bottom = work_area()
        if dock_on:

            w = h = BALL_SIZE
            x = right - BALL_SIZE // 2
            y = max(top + 8, bottom - BALL_CENTER_FROM_BOTTOM - BALL_SIZE // 2)
        else:
            w, h = WIN_W, WIN_H
            x = max(left, right - WIN_W - 24)
            y = max(top, bottom - WIN_H - 14)
        kwargs = {}
        if self.transparent:
            kwargs["transparent"] = True
        self.window = webview.create_window(
            WINDOW_TITLE,
            f"http://127.0.0.1:{self.port}/",
            js_api=JsApi(self),
            width=w,
            height=h,
            x=x,
            y=y,
            min_size=(56, 56),
            resizable=False,
            frameless=True,
            easy_drag=False,
            on_top=bool(ui.get("always_on_top", True)),
            shadow=False,
            background_color="#0a0e14",
            hidden=self.start_hidden,
            **kwargs,
        )
        self.window.events.closing += self._on_closing
        self.window.events.loaded += self._on_loaded
        return self.window

    def _on_closing(self):
        if self._quitting or not self.use_tray:
            if not self._quitting and not self._confirm_quit():
                return False
            return True

        log.info("Đóng cửa sổ → thu xuống khay (vẫn chạy và chống quá áp; muốn thoát hẳn bấm nút nguồn góc trên hoặc Thoát ở khay)")
        hwnd = find_window()
        if hwnd:
            hide_hwnd(hwnd)
        return False

    def _confirm_quit(self) -> bool:

        try:
            if not self.manager.guard_armed():
                return True
        except Exception:  # noqa: BLE001
            return True
        try:


            log.info("Yêu cầu thoát: đang hiện hộp xác nhận chống quá áp")
            self.show_window()
            owner = find_window() or 0
            MB_YESNO, MB_ICONWARNING, MB_DEFBUTTON2 = 0x04, 0x30, 0x100
            MB_SETFOREGROUND, MB_TOPMOST = 0x10000, 0x40000
            res = _user32.MessageBoxW(
                ctypes.c_void_p(owner) if owner else None,
                "Thoát sẽ dừng cả chống quá áp. / Quitting also stops the guard.\n"
                "Củ sạc không được tự ngắt đến khi mở lại. / No auto cut-off until restarted.\n\n"
                "Bạn chắc chắn thoát? / Quit?",
                WINDOW_TITLE,
                MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2 | MB_SETFOREGROUND | MB_TOPMOST)
            log.info("Hộp xác nhận thoát → %s", "Xác nhận thoát" if res == 6 else "Huỷ")
            return res == 6   # IDYES
        except Exception as exc:  # noqa: BLE001
            log.warning("Hộp xác nhận thoát lỗi (cho phép thoát): %s", exc)
            return True

    def show_window(self) -> None:
        hwnd = find_window()
        if hwnd:
            show_hwnd(hwnd)
            self.dock.wake()
            return
        try:
            self.window.show()
            self.window.restore()
            self.dock.wake()
        except Exception as exc:  # noqa: BLE001
            log.warning("Hiện cửa sổ thất bại: %s", exc)


    def _apply_topmost(self, on: bool) -> None:

        on = bool(on)
        changed = self._last_top is None or self._last_top != on
        self._last_top = on
        try:
            if self.window is not None:
                self.window.on_top = on
        except Exception as exc:  # noqa: BLE001
            log.debug("Lỗi đồng bộ pywebview window.on_top: %s", exc)
        hwnd = find_window()
        if hwnd:
            set_topmost_now(hwnd, on)
        if changed:
            log.info("Luôn trên cùng / Always on top → %s", on)

    def _on_ui_changed(self, ui: dict) -> None:
        self._apply_topmost(bool(ui.get("always_on_top", True)))

    def _watch_ui(self) -> None:
        applied = {
            "always_on_top": bool(self.manager.ui.get("always_on_top", True)),
            "auto_start": bool(self.manager.ui.get("auto_start", False)),
        }
        self._apply_topmost(applied["always_on_top"])
        if not self.manager.demo:
            try:
                if winutil.is_autostart_enabled() != applied["auto_start"]:
                    winutil.set_autostart(applied["auto_start"])
            except Exception as exc:  # noqa: BLE001
                log.warning("Đồng bộ tự khởi động ban đầu thất bại: %s", exc)
        while not self._watch_stop.wait(0.7):

            cur_top = bool(self.manager.ui.get("always_on_top", True))
            cur_start = bool(self.manager.ui.get("auto_start", False)) if not self.manager.demo else applied["auto_start"]
            if cur_top != applied["always_on_top"]:
                applied["always_on_top"] = cur_top
                self._apply_topmost(cur_top)
            if cur_start != applied["auto_start"]:
                applied["auto_start"] = cur_start
                winutil.set_autostart(cur_start)


    def _notify(self, title: str, message: str) -> None:
        if self.tray is not None:
            self.tray.notify(title, message)
        else:
            log.info("Thông báo (không có khay): [%s] %s", title, message)


    def _quit_watchdog(self, seconds: float = 10.0) -> None:

        time.sleep(seconds)
        log.error("Thoát quá %.0fs chưa xong, buộc kết thúc os._exit(0)", seconds)
        os._exit(0)

    def quit(self) -> None:

        with self._quit_lock:
            if self._quitting or self._confirming:
                return
            self._confirming = True
        try:
            allowed = self._confirm_quit()
        finally:
            self._confirming = False
        if not allowed:
            log.info("Đã huỷ thoát")
            return
        self._quitting = True
        log.info("Đang thoát: dừng luồng giám sát, bong bóng và khay")
        threading.Thread(target=self._quit_watchdog, args=(10.0,),
                         name="quit-watchdog", daemon=True).start()
        self._watch_stop.set()
        try:
            self.dock.stop()
        except Exception:  # noqa: BLE001
            pass
        if self.tray is not None:
            self.tray.stop()
        try:
            self.window.destroy()
        except Exception as exc:  # noqa: BLE001
            log.warning("Huỷ cửa sổ thất bại: %s (bộ canh 10s sẽ xử lý)", exc)

    def run(self) -> None:
        import webview

        prev_fg = 0
        try:
            if _user32 is not None:
                prev_fg = int(_user32.GetForegroundWindow() or 0)
        except Exception:  # noqa: BLE001
            prev_fg = 0
        self._create_window()
        if prev_fg and not self.start_hidden:
            threading.Thread(target=_give_back_foreground, args=(prev_fg, os.getpid()),
                             name="give-back-focus", daemon=True).start()
        if self.use_tray:
            try:
                self.tray = Tray(self)
                self.tray.start()
            except Exception as exc:  # noqa: BLE001
                log.warning("Khay khởi động lỗi (không ảnh hưởng cửa sổ chính): %s", exc)
                self.tray = None
                if self.start_hidden:
                    self.window.show()
        threading.Thread(target=self._watch_ui, name="ui-watch", daemon=True).start()
        if self.tray is not None:
            self.manager.set_notifier(self._notify)
        try:
            gap = self.manager.guard_gap()
            if gap and int(gap.get("seconds") or 0) >= 60:
                self._notify("Cảnh báo mất bảo vệ / Guard offline",
                             f"Lần trước ứng dụng ngoại tuyến / App was offline {fmt_gap(gap['seconds'])}, khi đó không có tự ngắt / no auto cut-off then")
        except Exception as exc:  # noqa: BLE001
            log.debug("Thông báo ngoại tuyến lúc khởi động lỗi: %s", exc)
        self.dock.start()
        icon = self._ico if os.path.exists(self._ico) else None
        log.info("Mở cửa sổ: %dx%d port=%d hidden=%s demo=%s",
                 WIN_W, WIN_H, self.port, self.start_hidden, self.manager.demo)

        storage = default_home() / "webview"
        webview.start(debug=False, icon=icon, storage_path=str(storage))


# ----------------------------------------------------------------------

# ----------------------------------------------------------------------
def acquire_single_instance() -> int | None:
    try:
        k32 = ctypes.windll.kernel32
        handle = k32.CreateMutexW(None, False, MUTEX_NAME)
        if not handle:
            return 0
        if k32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            k32.CloseHandle(handle)
            return None
        return int(handle)
    except Exception:  # noqa: BLE001
        return 0


def write_runtime(home: Path, port: int, demo: bool) -> Path:
    data_dir = home / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / "runtime.json"
    info = {"pid": os.getpid(), "port": port, "url": f"http://127.0.0.1:{port}/",
            "api": f"http://127.0.0.1:{port}/api/help", "demo": bool(demo),
            "version": __version__, "started_at": time.time()}
    try:
        path.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        log.warning("Ghi runtime.json thất bại: %s", exc)
    return path


def clear_runtime(path: Path) -> None:
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
        if info.get("pid") == os.getpid():
            path.unlink()
    except Exception:  # noqa: BLE001
        pass


# ----------------------------------------------------------------------
# main
# ----------------------------------------------------------------------
def main() -> int:
    args = parse_args()
    home = default_home()
    try:
        home.mkdir(parents=True, exist_ok=True)
    except Exception as exc:  # noqa: BLE001
        print(f"Không tạo được thư mục dữ liệu {home}: {exc}", file=sys.stderr)
        return 1
    if args.ui:  # tiến trình giao diện: không Bluetooth, không máy chủ
        run_ui(args.port or DEFAULT_PORT, WINDOW_TITLE, home)
        return 0
    setup_logging(home)
    log.info("===== Cuktech Widget %s khởi động argv=%s frozen=%s home=%s =====",
             __version__, sys.argv[1:], FROZEN, home)

    if not args.server_only:
        handle = acquire_single_instance()
        if handle is None:
            hwnd = find_window()
            runtime = home / "data" / "runtime.json"
            if hwnd:
                show_hwnd(hwnd)
            elif runtime.exists() and not args.autostart:  # đang chạy nền: chỉ mở cửa sổ
                run_ui(json.loads(runtime.read_text(encoding="utf-8"))["port"], WINDOW_TITLE, home)
            else:
                msgbox("Ứng dụng đang chạy rồi. / Already running.\nTìm biểu tượng tia sét ở khay hệ thống. / Check the tray icon.")
            return 0

    manager = DeviceManager(home, demo=args.demo)

    preferred = args.port or int(os.environ.get("CUKTECH_WIDGET_PORT", DEFAULT_PORT))
    srv: ServerThread | None = None
    port = preferred
    tried = 0
    while True:
        srv = ServerThread(manager, RES / "web", port=port)
        srv.start()
        srv.ready.wait(10)
        if srv.error is None:
            break
        tried += 1
        if args.port is not None or tried >= 10:
            text = f"Không khởi động được dịch vụ / Service failed (port {port}): {srv.error}"
            log.error(text)
            if not args.server_only:
                msgbox(text, error=True)
            else:
                print(text, file=sys.stderr)
            return 1
        log.warning("Cổng %d đã bị chiếm, thử cổng tiếp theo…", port)
        port += 1

    runtime_path = write_runtime(home, port, manager.demo)
    log.info("API: http://127.0.0.1:%d/api/help", port)
    manager.start()
    rc = 0
    try:
        if args.server_only:
            print(f"API cục bộ CUKTECH 10 GaN Charger Ultra 120W - By Phi đã chạy: http://127.0.0.1:{port}/api/help"
                  f" (demo={manager.demo}, Ctrl+C để thoát)", flush=True)
            while True:
                time.sleep(0.5)
        elif not args.widget:
            # Cửa sổ lớn (mặc định): đóng thì ẩn xuống khay, thoát hẳn từ biểu tượng khay.
            BackgroundApp(manager, port, WINDOW_TITLE, home, RES / "assets" / "icon.png",
                          hidden=args.autostart).run(use_tray=not args.no_tray)
        else:
            start_hidden = bool(args.autostart) and not args.no_tray
            app = WidgetApp(manager, port, start_hidden=start_hidden,
                            use_tray=not args.no_tray, transparent=not args.no_transparent)
            app.run()
    except KeyboardInterrupt:
        log.info("Nhận Ctrl+C, đang thoát")
    finally:
        log.info("Đang đóng…")
        try:
            manager.shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            srv.stop()
        except Exception:  # noqa: BLE001
            pass
        clear_runtime(runtime_path)
        log.info("Đã thoát")
    return rc


if __name__ == "__main__":
    sys.exit(main())
