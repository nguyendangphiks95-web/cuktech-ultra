"""Chạy nền nhẹ: không nạp trình duyệt. Cửa sổ chính là tiến trình riêng, đóng là giải phóng bộ nhớ."""
import ctypes
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import dock, winutil
from .pill import Pill

log = logging.getLogger("cuktech.background")
MIN_W = 0.5        # công suất tối thiểu được coi là đang sạc
IDLE_HIDE = 10     # giây không tải thì ẩn thanh
DEFAULTS = {"pin": False, "bx": None, "by": None, "ph": 44, "pw": 0, "names": {},
            "mode": "top"}  # khi không ghim: top = nổi trên app, under = không đè app, hide = ẩn
MODES = (("top", "Hiện khi sạc, nổi trên app"), ("under", "Hiện khi sạc, không đè lên app"),
         ("hide", "Ẩn hoàn toàn (chỉ hiện khi ghim)"))


def _read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def run_ui(port, title, home):
    """Tiến trình giao diện: chỉ có cửa sổ chính, đóng cửa sổ là thoát."""
    import webview
    state = home / "mini-v2.json"
    window = None

    def get_cfg():
        opt = {**DEFAULTS, **_read(state)}
        return {k: opt[k] for k in ("ph", "pw", "names")}

    def set_cfg(ph, pw, names):
        opt = {**DEFAULTS, **_read(state)}
        opt.update(ph=max(28, min(80, int(ph or 44))), pw=max(0, min(900, int(pw or 0))),
                   names={k: str(v)[:20] for k, v in dict(names).items() if v})
        state.write_text(json.dumps(opt), encoding="utf-8")
        return get_cfg()

    def set_compact(on):
        window.resize(*((420, 620) if on else (1120, 760)))

    window = webview.create_window(title, f"http://127.0.0.1:{port}/?win=1", width=1120, height=760,
                                   min_size=(400, 480), background_color="#17191b")
    window.expose(get_cfg, set_cfg, set_compact)
    webview.start(storage_path=str(home / "webview"), private_mode=False)


class BackgroundApp:
    def __init__(self, manager, port, title, home, icon_png, hidden=False):
        self.manager, self.port, self.title, self.home = manager, port, title, home
        self.icon_png, self.hidden = icon_png, hidden
        self.off_flag = home / "mini_off"
        self.quitting = self.dismissed = self.want = False
        self.stop = threading.Event()
        self.icon = self.ui = None
        self.state_file = home / "mini-v2.json"
        self.mtime = 0
        self.opt = dict(DEFAULTS)
        self._reload()
        if self.off_flag.exists():  # bản cũ: đã tắt "Hiện thanh khi sạc"
            self._set_mode("hide")

    def _set_mode(self, mode):
        self.off_flag.unlink(missing_ok=True)
        self.opt["mode"], self.dismissed = mode, False
        self._save()

    def _reload(self):
        """Đọc lại cài đặt khi cửa sổ chính vừa đổi."""
        try:
            mtime = self.state_file.stat().st_mtime_ns
        except OSError:
            return
        if mtime != self.mtime:
            self.mtime = mtime
            self.opt.update(_read(self.state_file))

    def _save(self):
        try:
            self.state_file.write_text(json.dumps(self.opt), encoding="utf-8")
        except OSError:
            log.warning("Không lưu được cài đặt thanh taskbar")

    def open(self):
        hwnd = dock.find_window(self.title) if sys.platform == "win32" else 0
        if hwnd:
            dock.show_window(hwnd, 9)  # SW_RESTORE
            ctypes.windll.user32.SetForegroundWindow(ctypes.c_void_p(hwnd))
            return
        if self.ui is not None and self.ui.poll() is None:
            return  # đang mở
        script = [] if getattr(sys, "frozen", False) else [str(Path(__file__).parent.parent / "app.py")]
        env = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
        self.ui = subprocess.Popen([sys.executable, *script, "--ui", "--port", str(self.port)], env=env)

    def bar_visible(self):
        return self.want and not self.quitting

    def dismiss(self):
        """Ẩn thanh đến lần sạc sau."""
        self.dismissed, self.want, self.opt["pin"] = True, False, False
        self._save()

    def toggle_pin(self):
        if self.opt["pin"]:
            self.dismiss()
        else:
            self.opt["pin"] = True
            self._save()

    def reset(self):
        self.opt.update({**DEFAULTS, "names": self.opt["names"]})
        self.dismissed = False
        self.off_flag.unlink(missing_ok=True)
        self._save()

    def _watch(self):
        last_load, autostart = 0.0, None
        while not self.stop.wait(1):
            try:
                self._reload()
                want = bool(self.manager.ui.get("auto_start", False))
                if not self.manager.demo and want != autostart:
                    winutil.set_autostart(want)
                    autostart = want
                devices = self.manager.overview()["devices"]
                if any(d["connected"] and d["total_power"] >= MIN_W for d in devices):
                    last_load = time.monotonic()
                charging = bool(last_load) and time.monotonic() - last_load < IDLE_HIDE
                if not charging:
                    self.dismissed = False
                auto = charging and not self.dismissed and self.opt["mode"] != "hide"
                self.want = bool(self.opt["pin"] or auto)
            except Exception:  # noqa: BLE001
                log.exception("Lỗi cập nhật thanh taskbar")

    def quit(self, *_):
        threading.Thread(target=self._quit, daemon=True).start()

    def _quit(self):
        # 0x34: Có/Không + cảnh báo; 6 = Có
        if self.manager.guard_armed() and ctypes.windll.user32.MessageBoxW(
                None, "Thoát ứng dụng? Chống quá áp và tự dừng sẽ ngừng hoạt động.", self.title, 0x40034) != 6:
            return
        self.quitting = True
        hwnd = dock.find_window(self.title)
        if hwnd:
            ctypes.windll.user32.PostMessageW(ctypes.c_void_p(hwnd), 0x10, 0, 0)  # WM_CLOSE
        if self.icon is not None:
            self.icon.stop()
        self.stop.set()

    def _toggle_autostart(self, *_):
        self.manager.update_ui({"auto_start": not self.manager.ui.get("auto_start", False)})

    def _start_tray(self):
        import pystray
        from PIL import Image
        item = pystray.MenuItem
        menu = pystray.Menu(
            item("Mở bảng điều khiển", lambda *_: self.open(), default=True),
            item("Ghim thanh (luôn hiện)", lambda *_: self.toggle_pin(), checked=lambda _: self.opt["pin"]),
            item("Khi không ghim", pystray.Menu(*[
                item(text, lambda *_, m=mode: self._set_mode(m), radio=True,
                     checked=lambda _, m=mode: self.opt["mode"] == m) for mode, text in MODES])),
            item("Đặt lại thanh về mặc định", lambda *_: self.reset()),
            item("Khởi động cùng Windows", self._toggle_autostart, enabled=not self.manager.demo,
                 checked=lambda _: bool(self.manager.ui.get("auto_start", False))),
            pystray.Menu.SEPARATOR,
            item("Thoát", self.quit))
        self.icon = pystray.Icon("cuktech-widget", Image.open(self.icon_png).resize((64, 64)), self.title, menu)
        threading.Thread(target=self.icon.run, daemon=True).start()

    def run(self, use_tray=True):
        if use_tray:
            try:
                self._start_tray()
                self.manager.set_notifier(lambda title, text: self.icon.notify(str(text), str(title)))
            except Exception:  # noqa: BLE001
                log.exception("Khay khởi động lỗi")
                self.icon = None
        if sys.platform == "win32":
            Pill(self).start()
        if not self.hidden or self.icon is None:
            self.open()
        threading.Thread(target=self._watch, daemon=True).start()
        while not self.stop.wait(0.5):
            # không có khay thì đóng cửa sổ là thoát
            if self.icon is None and self.ui is not None and self.ui.poll() is not None:
                break
        self.stop.set()
