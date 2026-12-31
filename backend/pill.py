"""Thanh taskbar dạng viên thuốc: cửa sổ Win32 trong suốt từng điểm ảnh (góc bo thật, không răng cưa)."""
import ctypes
import ctypes.wintypes as wt
import functools
import logging
import math
import threading
import time

from PIL import Image, ImageDraw, ImageFont

from . import dock

log = logging.getLogger("cuktech.pill")
HEIGHT = 44
COLORS = {"c1": "#2dd4ee", "c2": "#a78bfa", "c3": "#fbbf24", "a": "#4ade80"}


@functools.lru_cache(maxsize=12)  # không đọc lại font từ đĩa ở mỗi khung hình
def _font(name, size):
    try:
        return ImageFont.truetype(f"C:/Windows/Fonts/{name}", size)
    except OSError:
        return ImageFont.load_default(size)


def render(total, ports, scale, phase, names=None, min_width=0):
    """Vẽ viên thuốc ở độ phân giải gấp 3 rồi thu nhỏ để mép mịn."""
    k = scale * 3
    px = lambda v: int(round(v * k))
    big, bold, small = _font("segoeuib.ttf", px(15)), _font("segoeuib.ttf", px(12)), _font("segoeui.ttf", px(12))
    head = f"{total:.1f} W"
    chips = [((names or {}).get(n) or n.upper(), f"{w:.1f} W", COLORS[n]) for n, w in ports if w > .05]
    widths = [bold.getlength(n) + small.getlength(v) + px(26) for n, v, _ in chips]
    W = int(px(46) + big.getlength(head) + px(14) + sum(widths) + px(6) * len(widths))
    W = math.ceil(max(W, min_width * 3) / 3) * 3
    H = px(HEIGHT) // 3 * 3
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, W - 1, H - 1), H // 2, fill=(16, 22, 22, 255))
    edge = Image.new("RGBA", im.size, (0, 0, 0, 0))
    ImageDraw.Draw(edge).rounded_rectangle((0, 0, W - 1, H - 1), H // 2, outline=(255, 255, 255, 41), width=px(1))
    im.alpha_composite(edge)
    d = ImageDraw.Draw(im)
    ring = (px(14), H // 2 - px(11), px(36), H // 2 + px(11))
    d.arc(ring, 0, 360, fill="#2a3338", width=px(3))
    d.arc(ring, -90, -90 + min(360, total * 3), fill="#2dd4ee", width=px(3))
    if total >= .5:  # vệt sáng chạy quanh khi đang sạc
        a = phase * 360
        d.arc(ring, a, a + 70, fill="#ffffff", width=px(3))
    d.text((px(44), H // 2), head, font=big, fill="#eef2f6", anchor="lm")
    x = W - sum(widths) - px(6) * len(widths) - px(2)  # kéo dãn: các cổng nằm sát phải
    for (name, value, color), w in zip(chips, widths):
        box = (int(x), H // 2 - px(12), int(x + w), H // 2 + px(12))
        chip = Image.new("RGBA", (box[2] - box[0], box[3] - box[1]), "#1b2426")
        glow = Image.new("RGBA", chip.size, (0, 0, 0, 0))
        sx = phase * (chip.width + px(30)) - px(30)
        ImageDraw.Draw(glow).polygon([(sx, chip.height), (sx + px(14), 0), (sx + px(28), 0), (sx + px(14), chip.height)],
                                     fill=color + "40")
        chip.alpha_composite(glow)
        mask = Image.new("L", chip.size, 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, chip.width - 1, chip.height - 1), chip.height // 2, fill=255)
        im.paste(chip, box[:2], mask)
        d.text((x + px(10), H // 2), name, font=bold, fill=color, anchor="lm")
        d.text((x + px(16) + bold.getlength(name), H // 2), value, font=small, fill="#eef2f6", anchor="lm")
        x += w + px(6)
    return im.resize((W // 3, H // 3), Image.LANCZOS)


class _BMI(ctypes.Structure):
    _fields_ = [("size", wt.DWORD), ("w", wt.LONG), ("h", wt.LONG), ("planes", wt.WORD), ("bits", wt.WORD),
                ("rest", wt.DWORD * 6)]


class _MONITOR(ctypes.Structure):
    _fields_ = [("size", wt.DWORD), ("monitor", wt.RECT), ("work", wt.RECT), ("flags", wt.DWORD)]


def hidden_by_app(pill, area=None):
    """Ẩn thanh khi app toàn màn hình; nếu có area thì ẩn cả khi app đang dùng che vào vùng đó."""
    u = ctypes.WinDLL("user32")
    H = ctypes.c_void_p
    u.GetForegroundWindow.restype = H
    u.MonitorFromWindow.restype, u.MonitorFromWindow.argtypes = H, [H, wt.DWORD]
    u.GetMonitorInfoW.argtypes = [H, H]
    u.GetWindowRect.argtypes = [H, H]
    u.GetClassNameW.argtypes = [H, wt.LPWSTR, ctypes.c_int]
    u.GetWindowLongW.argtypes = [H, ctypes.c_int]
    top = u.GetForegroundWindow()
    if not top or top == pill:
        return False
    name = ctypes.create_unicode_buffer(64)
    u.GetClassNameW(top, name, 64)
    if name.value in ("Progman", "WorkerW", "Shell_TrayWnd"):  # màn hình nền, taskbar
        return False
    screen = u.MonitorFromWindow(top, 2)
    if screen != u.MonitorFromWindow(pill, 2):
        return False
    info, r = _MONITOR(size=ctypes.sizeof(_MONITOR)), wt.RECT()
    if not u.GetMonitorInfoW(screen, ctypes.byref(info)) or not u.GetWindowRect(top, ctypes.byref(r)):
        return False
    # bỏ qua bảng nổi của taskbar/Smooth (luôn trên cùng hoặc cửa sổ công cụ)
    if area and not u.GetWindowLongW(top, -20) & (0x8 | 0x80):
        seen = wt.RECT()  # phần nhìn thấy, không tính viền tàng hình của cửa sổ phóng to
        dwm = ctypes.WinDLL("dwmapi")
        dwm.DwmGetWindowAttribute.argtypes = [H, wt.DWORD, H, wt.DWORD]
        if dwm.DwmGetWindowAttribute(top, 9, ctypes.byref(seen), ctypes.sizeof(seen)) != 0:
            seen = r
        left, up, right, down = area
        if seen.left < right and seen.right > left and seen.top < down and seen.bottom > up:
            return True
    m = info.monitor
    covers = r.left <= m.left and r.top <= m.top and r.right >= m.right and r.bottom >= m.bottom
    # cửa sổ phóng to bình thường vẫn còn thanh tiêu đề (WS_CAPTION), không tính là toàn màn hình
    return covers and u.GetWindowLongW(top, -16) & 0x00C00000 != 0x00C00000


class Pill(threading.Thread):
    def __init__(self, app):
        super().__init__(daemon=True, name="pill")
        self.app, self.drag, self.data, self.read_at, self.visible = app, None, (0, []), 0, False
        self.pos = (0, 0, 0, 0)
        self.sizing, self.size = None, (0, 0)
        self.drawn = None

    def run(self):
        try:
            self._run()
        except Exception:  # noqa: BLE001
            log.exception("Thanh taskbar lỗi")

    def _run(self):
        u, g, k = ctypes.WinDLL("user32"), ctypes.WinDLL("gdi32"), ctypes.WinDLL("kernel32")
        H = ctypes.c_void_p
        PROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, H, wt.UINT, wt.WPARAM, wt.LPARAM)

        class WC(ctypes.Structure):
            _fields_ = [("style", wt.UINT), ("proc", PROC), ("cx", ctypes.c_int), ("wx", ctypes.c_int),
                        ("inst", H), ("icon", H), ("cursor", H), ("brush", H), ("menu", wt.LPCWSTR), ("name", wt.LPCWSTR)]

        for fn, res, args in (
            (u.DefWindowProcW, ctypes.c_ssize_t, [H, wt.UINT, wt.WPARAM, wt.LPARAM]),
            (u.CreateWindowExW, H, [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD] + [ctypes.c_int] * 4 + [H] * 4),
            (u.LoadCursorW, H, [H, H]), (u.GetDC, H, [H]), (u.ReleaseDC, ctypes.c_int, [H, H]),
            (u.UpdateLayeredWindow, wt.BOOL, [H, H, H, H, H, H, wt.DWORD, H, wt.DWORD]),
            (u.SetWindowPos, wt.BOOL, [H, H] + [ctypes.c_int] * 4 + [wt.UINT]),
            (u.ShowWindow, wt.BOOL, [H, ctypes.c_int]), (u.SetCapture, H, [H]),
            (u.SetTimer, H, [H, H, wt.UINT, H]), (u.SetCursor, H, [H]),
            (k.GetModuleHandleW, H, [wt.LPCWSTR]), (g.CreateCompatibleDC, H, [H]),
            (g.CreateDIBSection, H, [H, H, wt.UINT, ctypes.POINTER(H), H, wt.DWORD]),
            (g.SelectObject, H, [H, H]), (g.DeleteObject, wt.BOOL, [H]), (g.DeleteDC, wt.BOOL, [H])):
            fn.restype, fn.argtypes = res, args
        self.u, self.g = u, g

        def proc(hwnd, msg, wp, lp):
            try:
                if msg == 0x0113:    # WM_TIMER
                    self._frame(hwnd)
                elif msg == 0x0020 and self._on_grip():  # WM_SETCURSOR: mũi tên đổi cỡ
                    u.SetCursor(u.LoadCursorW(None, 32642))
                    return 1
                elif msg == 0x0201 and self._on_grip():  # kéo đầu trái để đổi cỡ
                    u.SetCapture(hwnd)
                    self.sizing = (dock.cursor_pos(), self.size[0], self.app.opt["ph"])
                elif msg == 0x0200 and self.sizing:
                    (sx, sy), width, ph = self.sizing
                    cx, cy = dock.cursor_pos()
                    scale = dock.get_dpi_scale(hwnd)
                    if cx != sx:
                        self.app.opt["pw"] = max(0, min(900, int((width + sx - cx) / scale)))
                    self.app.opt["ph"] = max(28, min(80, ph + int((sy - cy) / scale)))
                    self._frame(hwnd)
                elif msg == 0x0202 and self.sizing:
                    self.sizing = None
                    u.ReleaseCapture()
                    self.app._save()
                elif msg == 0x0201:  # nhấn chuột trái: bắt đầu kéo
                    u.SetCapture(hwnd)
                    self.drag = (dock.cursor_pos(), self._corner(), False)
                elif msg == 0x0200 and self.drag:
                    (sx, sy), (bx, by), moved = self.drag
                    cx, cy = dock.cursor_pos()
                    if moved or abs(cx - sx) + abs(cy - sy) > 4:
                        self.drag = ((sx, sy), (bx, by), True)
                        self.app.opt.update(bx=bx + cx - sx, by=by + cy - sy)
                        self._frame(hwnd)
                elif msg == 0x0202 and self.drag:  # thả chuột
                    moved, self.drag = self.drag[2], None
                    u.ReleaseCapture()
                    if moved:
                        home = self._home_y()
                        if abs(self.app.opt["by"] - home) < 30:  # hút vào hàng taskbar
                            self.app.opt["by"] = home
                        self.app._save()
                elif msg == 0x0203:  # nhấp đúp: mở bảng điều khiển
                    threading.Thread(target=self.app.open, daemon=True).start()
                elif msg == 0x0205:  # chuột phải: ẩn đến lần sạc sau
                    self.app.dismiss()
                else:
                    return u.DefWindowProcW(hwnd, msg, wp, lp)
            except Exception:  # noqa: BLE001
                log.exception("Lỗi thanh taskbar")
            return 0

        self.proc = PROC(proc)  # giữ tham chiếu
        inst = k.GetModuleHandleW(None)
        wc = WC(style=0x0008, proc=self.proc, inst=inst, cursor=u.LoadCursorW(None, 32512), name="CuktechPill")
        u.RegisterClassW(ctypes.byref(wc))
        # LAYERED | TOOLWINDOW | TOPMOST | NOACTIVATE
        hwnd = u.CreateWindowExW(0x80000 | 0x80 | 0x8 | 0x08000000, "CuktechPill", "CUKTECH Pill", 0x80000000,
                                 0, 0, 1, 1, None, None, inst, None)
        u.SetTimer(hwnd, 1, 66, None)
        msg = wt.MSG()
        while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u.TranslateMessage(ctypes.byref(msg))
            u.DispatchMessageW(ctypes.byref(msg))

    def _on_grip(self):
        """Con trỏ đang ở đầu bo tròn bên trái (vùng đổi cỡ)."""
        bx, _ = self._corner()
        w, h = self.size
        return 0 <= dock.cursor_pos()[0] - (bx - w) <= h // 3

    def _home_y(self):
        scale = dock.get_dpi_scale(0)
        return self.u.GetSystemMetrics(1) - int(3 * scale)

    def _corner(self):
        """Góc phải dưới đã lưu; chưa có thì đặt cạnh khay hệ thống."""
        right = dock.work_area_px()[2]
        bx, by = self.app.opt["bx"], self.app.opt["by"]
        return (right - 420 if bx is None else bx), (self._home_y() if by is None else by)

    def _frame(self, hwnd):
        u, g = self.u, self.g
        area = None
        if self.app.opt["mode"] == "under" and not self.app.opt["pin"]:
            (bx, by), (w, h) = self._corner(), self.size
            area = (bx - w, by - h, bx, by)
        if not self.app.bar_visible() or (not self.drag and not self.sizing and hidden_by_app(hwnd, area)):
            if self.visible:
                u.ShowWindow(hwnd, 0)
                self.visible = False
            return
        now = time.monotonic()
        if now - self.read_at >= 1:
            self.read_at = now
            devs = [d for d in self.app.manager.overview()["devices"] if d["connected"]]
            d = max(devs, key=lambda d: d["total_power"], default=None)
            self.data = (d["total_power"], [(n, d["ports"][n]["power"]) for n in COLORS if n in d["ports"]]) if d else (0, [])
            u.SetWindowPos(hwnd, ctypes.c_void_p(-1), 0, 0, 0, 0, 0x13)
        scale, opt = dock.get_dpi_scale(hwnd), self.app.opt
        total, ports = self.data
        moving = total >= .5 or any(w > .05 for _, w in ports)
        key = (str(self.data), scale, opt["ph"], opt["pw"], str(opt["names"]), self._corner())
        if self.visible and not moving and key == self.drawn:
            return  # hình đứng yên thì không vẽ lại
        self.drawn = key
        zoom = opt["ph"] / HEIGHT
        im = render(*self.data, scale * zoom, (now / 1.8) % 1, opt["names"], int(opt["pw"] * scale))
        w, h = self.size = im.size
        r, gr, b, a = im.convert("RGBa").split()
        raw = Image.merge("RGBA", (b, gr, r, a)).tobytes()
        bx, by = self._corner()
        screen = u.GetDC(None)
        mem = g.CreateCompatibleDC(screen)
        bits = ctypes.c_void_p()
        info = _BMI(size=40, w=w, h=-h, planes=1, bits=32)
        bmp = g.CreateDIBSection(mem, ctypes.byref(info), 0, ctypes.byref(bits), None, 0)
        ctypes.memmove(bits, raw, len(raw))
        old = g.SelectObject(mem, bmp)
        dst, size, src = wt.POINT(bx - w, by - h), wt.SIZE(w, h), wt.POINT(0, 0)
        blend = (ctypes.c_ubyte * 4)(0, 0, 255, 1)
        u.UpdateLayeredWindow(hwnd, screen, ctypes.byref(dst), ctypes.byref(size), mem, ctypes.byref(src), 0,
                              ctypes.byref(blend), 2)
        g.SelectObject(mem, old)
        g.DeleteObject(bmp)
        g.DeleteDC(mem)
        u.ReleaseDC(None, screen)
        if not self.visible:
            u.ShowWindow(hwnd, 4)
            self.visible = True
