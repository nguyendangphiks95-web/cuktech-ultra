
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import logging
import sys
import threading
import time
from typing import Any, Callable, Optional

log = logging.getLogger("cuktech.dock")


PANEL_W, PANEL_H = 366, 524
PANEL_MARGIN_RIGHT, PANEL_MARGIN_BOTTOM = 24, 14
PANEL_MARGIN_LEFT, PANEL_MARGIN_TOP = 24, 14
BALL_SIZE = 68
BALL_CENTER_FROM_BOTTOM = 150
HOVER_PAD = 22
HOVER_OPEN_DELAY = 0.16
LEAVE_DELAY = 0.65
COLLAPSE_COOLDOWN = 0.6
GRACE_AFTER_SHOW = 5.0
POLL_SEC = 0.05
COLLAPSE_ANIM_SEC = 0.17
EXPAND_GRACE = 0.65
BALL_DRAG_THRESHOLD = 4.0
PANEL_DRAG_THRESHOLD = 4.0
BALL_SNAP_DIST = 26.0
PANEL_DRAG_SNAP = 22.0
PANEL_HEADER_H = 44.0
BALL_DOCKS = ("left", "right", "top", "bottom", "")

user32 = ctypes.windll.user32 if sys.platform == "win32" else None


SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
SPI_GETWORKAREA = 48
ACCENT_DISABLED = 0
ACCENT_ENABLE_BLURBEHIND = 3
WCA_ACCENT_POLICY = 19


class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _AccentPolicy(ctypes.Structure):
    _fields_ = [("AccentState", ctypes.c_int), ("AccentFlags", ctypes.c_int),
                ("GradientColor", ctypes.c_uint), ("AnimationId", ctypes.c_int)]


class _WinCompAttrData(ctypes.Structure):
    _fields_ = [("Attribute", ctypes.c_int), ("Data", ctypes.c_void_p), ("SizeOfData", ctypes.c_size_t)]


# ----------------------------------------------------------------------

# ----------------------------------------------------------------------
def find_window(title: str) -> int:
    try:
        return int(user32.FindWindowW(None, title) or 0)
    except Exception:  # noqa: BLE001
        return 0


def get_dpi_scale(hwnd: int) -> float:
    try:
        dpi = user32.GetDpiForWindow(ctypes.c_void_p(hwnd))
        if dpi:
            return float(dpi) / 96.0
    except Exception:  # noqa: BLE001
        pass
    return 1.0


def work_area_px() -> tuple[int, int, int, int]:
    r = _RECT()
    try:
        if user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(r), 0):
            return int(r.left), int(r.top), int(r.right), int(r.bottom)
    except Exception:  # noqa: BLE001
        pass
    return 0, 0, 1920, 1040


def cursor_pos() -> tuple[int, int]:
    pt = wt.POINT()
    try:
        user32.GetCursorPos(ctypes.byref(pt))
    except Exception:  # noqa: BLE001
        pass
    return int(pt.x), int(pt.y)


def window_rect(hwnd: int) -> tuple[int, int, int, int]:
    r = _RECT()
    if user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(r)):
        return int(r.left), int(r.top), int(r.right - r.left), int(r.bottom - r.top)
    return 0, 0, 0, 0


def show_window(hwnd: int, cmd: int) -> None:
    try:
        user32.ShowWindow(ctypes.c_void_p(hwnd), cmd)
    except Exception as exc:  # noqa: BLE001
        log.debug("ShowWindow(%s) lỗi: %s", cmd, exc)


def set_window_rect(hwnd: int, rect: tuple[int, int, int, int]) -> bool:
    x, y, w, h = (int(v) for v in rect)
    try:
        return bool(user32.SetWindowPos(ctypes.c_void_p(hwnd), None, x, y, w, h,
                                        SWP_NOZORDER | SWP_NOACTIVATE))
    except Exception:  # noqa: BLE001
        return False


def move_window(hwnd: int, x: int, y: int, w: int, h: int) -> bool:

    try:
        return bool(user32.SetWindowPos(ctypes.c_void_p(hwnd), None, int(x), int(y), int(w), int(h),
                                        SWP_NOZORDER | SWP_NOACTIVATE))
    except Exception:  # noqa: BLE001
        return False


def is_minimized(hwnd: int) -> bool:
    return bool(user32.IsIconic(ctypes.c_void_p(hwnd)))


def is_window_visible(hwnd: int) -> bool:
    return bool(user32.IsWindowVisible(ctypes.c_void_p(hwnd)))


def left_mouse_down() -> bool:
    try:
        return bool(user32.GetAsyncKeyState(0x01) & 0x8000)
    except Exception:  # noqa: BLE001
        return False


def ensure_topmost(hwnd: int) -> None:

    try:
        ex = int(user32.GetWindowLongW(ctypes.c_void_p(hwnd), GWL_EXSTYLE)) & 0xFFFFFFFF
        if ex & WS_EX_TOPMOST:
            return
        user32.SetWindowPos(ctypes.c_void_p(hwnd), ctypes.c_void_p(-1), 0, 0, 0, 0,
                            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
    except Exception as exc:  # noqa: BLE001
        log.debug("ensure_topmost lỗi: %s", exc)


def set_tool_window(hwnd: int, on: bool) -> None:

    try:
        ex = int(user32.GetWindowLongW(ctypes.c_void_p(hwnd), GWL_EXSTYLE))
        if on:
            new = (ex | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
        else:
            new = ex & ~WS_EX_TOOLWINDOW
        if new != ex:
            user32.SetWindowLongW(ctypes.c_void_p(hwnd), GWL_EXSTYLE, new)
            user32.SetWindowPos(ctypes.c_void_p(hwnd), None, 0, 0, 0, 0,
                                SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)
    except Exception as exc:  # noqa: BLE001
        log.debug("set_tool_window lỗi: %s", exc)


def apply_backdrop(hwnd: int, mode: str) -> bool:

    try:
        if mode == "blur":
            accent = _AccentPolicy(ACCENT_ENABLE_BLURBEHIND, 0, 0x00000000, 0)
        else:
            accent = _AccentPolicy(ACCENT_DISABLED, 0, 0x00000000, 0)
        data = _WinCompAttrData(WCA_ACCENT_POLICY, ctypes.addressof(accent), ctypes.sizeof(accent))
        res = user32.SetWindowCompositionAttribute(ctypes.c_void_p(hwnd), ctypes.byref(data))
        return bool(res)
    except Exception as exc:  # noqa: BLE001
        log.debug("apply_backdrop(%s) lỗi: %s", mode, exc)
        return False


# ----------------------------------------------------------------------

# ----------------------------------------------------------------------
def _clamp(v: float, lo: float, hi: float) -> int:
    if hi < lo:
        hi = lo
    return int(max(lo, min(v, hi)))


def _clean_pos(pos: Any) -> Optional[dict]:
    if not isinstance(pos, dict):
        return None
    dock = pos.get("dock", "")
    if dock not in BALL_DOCKS:
        dock = ""
    try:
        x = float(pos.get("x"))
        y = float(pos.get("y"))
    except (TypeError, ValueError):
        return None
    if not (x == x and y == y):
        return None
    return {"dock": dock, "x": x, "y": y}


def collapsed_size(scale: float) -> int:
    return max(8, round(BALL_SIZE * scale))


def collapsed_rect(scale: float, pos: Any = None) -> tuple[int, int, int, int]:

    l, t, r, b = work_area_px()
    s = collapsed_size(scale)
    p = _clean_pos(pos)
    if p is None:
        dock = "right"
        cy = b - round(BALL_CENTER_FROM_BOTTOM * scale)
        y = cy - s // 2
        x = r - s // 2
    else:
        dock = p["dock"]
        x = l + round(p["x"] * scale)
        y = t + round(p["y"] * scale)
    if dock == "right":
        x = r - s // 2
        y = _clamp(y, t, b - s)
    elif dock == "left":
        x = l - s // 2
        y = _clamp(y, t, b - s)
    elif dock == "top":
        y = t - s // 2
        x = _clamp(x, l, r - s)
    elif dock == "bottom":
        y = b - s // 2
        x = _clamp(x, l, r - s)
    else:
        x = _clamp(x, l, r - s)
        y = _clamp(y, t, b - s)
    return x, y, s, s


def ball_rect(scale: float, pos: Any = None) -> tuple[int, int, int, int]:

    return collapsed_rect(scale, pos)


def panel_rect(scale: float, pos: Any = None) -> tuple[int, int, int, int]:

    l, t, r, b = work_area_px()
    w, h = round(PANEL_W * scale), round(PANEL_H * scale)
    bx, by, bs, _ = collapsed_rect(scale, pos)
    left_side = (bx + bs / 2.0) < (l + r) / 2.0
    top_side = (by + bs / 2.0) < (t + b) / 2.0
    x = l + round(PANEL_MARGIN_LEFT * scale) if left_side else r - w - round(PANEL_MARGIN_RIGHT * scale)
    y = t + round(PANEL_MARGIN_TOP * scale) if top_side else b - h - round(PANEL_MARGIN_BOTTOM * scale)
    x = _clamp(x, l, r - w)
    y = _clamp(y, t, b - h)
    return x, y, w, h


def fold_origin(scale: float, pos: Any = None) -> tuple[float, float]:

    px, py, _pw, _ph = panel_rect(scale, pos)
    bx, by, bs, _ = collapsed_rect(scale, pos)
    ox = ((bx + bs / 2.0) - px) / (scale or 1.0)
    oy = ((by + bs / 2.0) - py) / (scale or 1.0)
    return round(ox, 1), round(oy, 1)


def _in_rect(cx: int, cy: int, rect: tuple[int, int, int, int], pad: int = 0) -> bool:
    x, y, w, h = rect
    return (x - pad) <= cx <= (x + w + pad) and (y - pad) <= cy <= (y + h + pad)


def _edge_state(rx: int, ry: int, rw: int, rh: int, l: int, t: int, r: int, b: int) -> tuple[str, float]:

    d = {
        "left": float(rx - l),
        "right": float(r - (rx + rw)),
        "top": float(ry - t),
        "bottom": float(b - (ry + rh)),
    }
    edge = min(d, key=lambda k: d[k])
    return edge, d[edge]


# ----------------------------------------------------------------------

# ----------------------------------------------------------------------
class DockController(threading.Thread):


    def __init__(self, title: str, ui_getter: Callable[[], dict],
                 js_eval: Optional[Callable[[str], Any]] = None,
                 on_ball_pos: Optional[Callable[[dict], Any]] = None):
        super().__init__(name="dock-ball", daemon=True)
        self.title = title
        self._ui = ui_getter
        self._js_eval = js_eval
        self._on_ball_pos = on_ball_pos
        self._stop = threading.Event()
        self._hold = False
        self._force_collapse = False
        self._wake = False
        self._pinned = False
        self._grace_until = 0.0
        self._suppress_until = 0.0
        self._hover_since: Optional[float] = None
        self._leave_at = 0.0
        self._leave_force = False
        self._outside_since: Optional[float] = None
        self._mode = ""
        self._geo: Optional[tuple[int, int, int, int]] = None
        self._style: Optional[tuple[str, str]] = None
        self._tool: Optional[bool] = None
        self._dock_prev = False
        self._meta_sent: Optional[tuple] = None
        self._err_at = 0.0

        self._press_active = False
        self._dragging = False
        self._panel_drag = False
        self._drag_lock = threading.RLock()


    def set_hold(self, hold: bool) -> None:
        self._hold = bool(hold)

    def collapse_now(self) -> None:
        self._pinned = False
        self._hover_since = None
        self._force_collapse = True
        if self._leave_at:
            self._leave_force = True
        self._suppress_until = time.monotonic() + COLLAPSE_COOLDOWN

    def wake(self) -> None:

        self._wake = True
        self._grace_until = time.monotonic() + GRACE_AFTER_SHOW
        self._outside_since = None
        self._hover_since = None

    def pin_current(self) -> bool:

        if self._mode != "panel":
            return False
        self._pinned = True
        self._outside_since = None
        self._hover_since = None
        if self._leave_at:
            self._cancel_leave()
        return True

    def begin_ball_press(self) -> bool:

        with self._drag_lock:
            if self._mode != "ball" or self._press_active or self._panel_drag:
                return False
            self._press_active = True
        self._hover_since = None
        threading.Thread(target=self._ball_press_thread, name="dock-ball-press", daemon=True).start()
        return True

    def begin_panel_drag(self) -> bool:

        with self._drag_lock:
            if self._mode != "panel" or self._panel_drag or self._press_active:
                return False
            self._panel_drag = True
        log.info("Bắt đầu kéo bảng")
        self._hover_since = None
        threading.Thread(target=self._panel_drag_thread, name="dock-panel-drag", daemon=True).start()
        return True

    def stop(self) -> None:
        self._stop.set()


    def _page(self, script: str) -> Any:
        if self._js_eval is None:
            return None
        try:
            return self._js_eval(script)
        except Exception as exc:  # noqa: BLE001
            log.debug("Chạy script trang thất bại: %s", exc)
            return None

    def _push_meta(self, scale: float, pos: Any) -> None:

        p = _clean_pos(pos)
        dock = p["dock"] if p is not None else "right"
        try:
            ox, oy = fold_origin(scale, pos)
        except Exception:  # noqa: BLE001
            ox, oy = 0.0, 0.0
        sig = (dock, bool(self._pinned), ox, oy)
        if sig == self._meta_sent:
            return
        meta = json.dumps({"dock": dock, "pinned": bool(self._pinned), "ox": ox, "oy": oy})
        ok = self._page("window.__setDockState && window.__setDockState(" + meta + ")")
        if ok:
            self._meta_sent = sig

    def _save_ball_pos(self, pos: dict) -> None:
        if self._on_ball_pos is None:
            return
        try:
            self._on_ball_pos(pos)
        except Exception as exc:  # noqa: BLE001
            log.warning("Lưu vị trí bong bóng thất bại: %s", exc)

    def _cur_bg(self) -> str:
        bg = (self._ui() or {}).get("background", "solid")
        return bg if bg in ("solid", "clear", "blur") else "solid"

    def _ui_pos(self) -> Optional[dict]:
        ui = self._ui() or {}
        return _clean_pos(ui.get("ball_pos"))

    def _begin_leave(self, now: float, force: bool) -> bool:

        if self._leave_at:
            if force:
                self._leave_force = True
            return True
        ok = self._page("window.__dockAnim && window.__dockAnim('out')")
        if not ok:
            return False
        self._leave_at = now + COLLAPSE_ANIM_SEC
        self._leave_force = bool(force)
        return True

    def _cancel_leave(self) -> None:

        if not self._leave_at:
            return
        self._leave_at = 0.0
        self._leave_force = False
        self._page("window.__dockAnim && window.__dockAnim('cancel')")


    def _ball_press_thread(self) -> None:

        dragging = False
        try:
            hwnd = find_window(self.title)
            if not hwnd:
                return
            scale = get_dpi_scale(hwnd)
            cx0, cy0 = cursor_pos()
            rx, ry, rw, rh = window_rect(hwnd)
            threshold = round(BALL_DRAG_THRESHOLD * scale)
            while True:
                down = left_mouse_down()
                cx, cy = cursor_pos()
                if not dragging:
                    if abs(cx - cx0) >= threshold or abs(cy - cy0) >= threshold:
                        dragging = True
                        self._dragging = True
                        self._page("window.__setBallDrag && window.__setBallDrag(true)")
                    elif not down:
                        break
                    else:
                        time.sleep(0.01)
                        continue
                if dragging:
                    nx, ny = rx + (cx - cx0), ry + (cy - cy0)
                    move_window(hwnd, nx, ny, rw, rh)
                    self._geo = (nx, ny, rw, rh)
                    if not down:
                        break
                    time.sleep(0.012)
            if not dragging:

                if self._mode == "ball":
                    self._pinned = True
                    self._hover_since = None
                    self._grace_until = max(self._grace_until, time.monotonic() + EXPAND_GRACE)
                    self._apply(hwnd, panel_rect(scale, self._ui_pos()), "panel", self._cur_bg())
                    self._outside_since = None
                    self._push_meta(scale, self._ui_pos())
                return

            x, y, w, h = window_rect(hwnd)
            l, t, r, b = work_area_px()
            edge, dist = _edge_state(x, y, w, h, l, t, r, b)
            snap = round(BALL_SNAP_DIST * scale)
            now = time.monotonic()
            if dist <= snap:
                if edge in ("left", "right"):
                    bx = (l - w // 2) if edge == "left" else (r - w // 2)
                    by = _clamp(y, t, b - h)
                else:
                    by = (t - h // 2) if edge == "top" else (b - h // 2)
                    bx = _clamp(x, l, r - w)
                pos = {"dock": edge, "x": round((bx - l) / scale, 1), "y": round((by - t) / scale, 1)}
            else:
                bx = _clamp(x, l, r - w)
                by = _clamp(y, t, b - h)
                pos = {"dock": "", "x": round((bx - l) / scale, 1), "y": round((by - t) / scale, 1)}
            self._save_ball_pos(pos)
            self._pinned = False
            self._suppress_until = now + COLLAPSE_COOLDOWN
            self._apply(hwnd, collapsed_rect(scale, pos), "ball", self._cur_bg())
        except Exception:  # noqa: BLE001
            log.exception("Lỗi xử lý kéo bong bóng")
        finally:
            self._dragging = False
            self._press_active = False
            self._hover_since = None
            self._outside_since = None
            self._page("window.__setBallDrag && window.__setBallDrag(false)")

    def _panel_drag_thread(self) -> None:

        try:
            hwnd = find_window(self.title)
            if not hwnd:
                return
            scale = get_dpi_scale(hwnd)
            cx0, cy0 = cursor_pos()
            rx, ry, rw, rh = window_rect(hwnd)
            threshold = round(PANEL_DRAG_THRESHOLD * scale)
            moved = False
            while left_mouse_down():
                cx, cy = cursor_pos()
                if not moved and (abs(cx - cx0) >= threshold or abs(cy - cy0) >= threshold):
                    moved = True
                if moved:
                    nx, ny = rx + (cx - cx0), ry + (cy - cy0)
                    move_window(hwnd, nx, ny, rw, rh)
                    self._geo = (nx, ny, rw, rh)
                time.sleep(0.012)
            cx, cy = cursor_pos()
            if not moved:
                return
            x, y, w, h = window_rect(hwnd)
            l, t, r, b = work_area_px()
            edge, dist = _edge_state(x, y, w, h, l, t, r, b)
            snap = round(PANEL_DRAG_SNAP * scale)
            now = time.monotonic()
            log.info("Kéo bảng xong: rect=%s edge=%s dist=%.1f snap=%d", (x, y, w, h), edge, dist, snap)
            if dist <= snap:

                pos = self._dock_pos_for_edge(edge, cx, cy, scale)
                log.info("Bảng dính cạnh → %s pos=%s", edge, pos)
                self._save_ball_pos(pos)
                self._pinned = False
                self._suppress_until = now + COLLAPSE_COOLDOWN
                self._apply(hwnd, collapsed_rect(scale, pos), "ball", self._cur_bg())
            else:

                self._apply(hwnd, panel_rect(scale, self._ui_pos()), "panel", self._cur_bg())
        except Exception:  # noqa: BLE001
            log.exception("Lỗi xử lý kéo bảng")
        finally:
            self._panel_drag = False
            self._hover_since = None
            self._outside_since = None

    def _dock_pos_for_edge(self, edge: str, cx: int, cy: int, scale: float) -> dict:

        l, t, r, b = work_area_px()
        s = collapsed_size(scale)
        if edge in ("left", "right"):
            bx = (l - s // 2) if edge == "left" else (r - s // 2)
            by = _clamp(cy - s // 2, t, b - s)
        else:
            by = (t - s // 2) if edge == "top" else (b - s // 2)
            bx = _clamp(cx - s // 2, l, r - s)
        return {"dock": edge, "x": round((bx - l) / scale, 1), "y": round((by - t) / scale, 1)}


    def run(self) -> None:
        while not self._stop.wait(POLL_SEC):
            try:
                self._tick()
            except Exception as exc:  # noqa: BLE001
                now = time.monotonic()
                if now - self._err_at > 5.0:
                    self._err_at = now
                    log.exception("Lỗi giám sát dock: %s", exc)

    def _tick(self) -> None:
        if user32 is None:
            return
        hwnd = find_window(self.title)
        if not hwnd:
            return
        ui = self._ui() or {}
        dock_on = bool(ui.get("dock_ball", True))
        bg = ui.get("background", "solid")
        if bg not in ("solid", "clear", "blur"):
            bg = "solid"
        pos = _clean_pos(ui.get("ball_pos"))
        if self._tool != dock_on:
            set_tool_window(hwnd, dock_on)
            self._tool = dock_on
        if bool(ui.get("always_on_top", True)):
            ensure_topmost(hwnd)
        scale = get_dpi_scale(hwnd)
        now = time.monotonic()
        self._push_meta(scale, pos)


        if self._press_active or self._dragging or self._panel_drag:
            return


        if not dock_on:
            self._dock_prev = False
            self._pinned = False
            self._hover_since = None
            if self._leave_at:
                self._leave_at = 0.0
                self._leave_force = False
                self._page("window.__dockAnim && window.__dockAnim('clear')")
            self._apply(hwnd, panel_rect(scale, pos), "panel", bg)
            self._outside_since = None
            self._wake = False
            return


        if self._wake:
            self._wake = False
            self._force_collapse = False
            self._hover_since = None
            if self._leave_at:
                self._leave_at = 0.0
                self._leave_force = False
                self._page("window.__dockAnim && window.__dockAnim('cancel')")
            self._apply(hwnd, panel_rect(scale, pos), "panel", bg)
            self._outside_since = None
            return


        if not self._dock_prev:
            self._dock_prev = True
            self._leave_at = 0.0
            self._leave_force = False
            self._pinned = False
            self._hover_since = None
            self._outside_since = None
            self._suppress_until = now + 0.35
            self._apply(hwnd, collapsed_rect(scale, pos), "ball", bg)
            return

        if is_minimized(hwnd) or not is_window_visible(hwnd):
            return
        cx, cy = cursor_pos()
        pad = round(HOVER_PAD * scale)
        brect = collapsed_rect(scale, pos)


        if self._mode == "ball":
            if self._geo != brect:
                self._apply(hwnd, brect, "ball", bg)
                return
            if now >= self._suppress_until and _in_rect(cx, cy, brect, pad):
                if left_mouse_down():
                    self._hover_since = None
                    if self.begin_ball_press():
                        return
                if self._hover_since is None:
                    self._hover_since = now
                if now - self._hover_since >= HOVER_OPEN_DELAY:
                    self._hover_since = None
                    self._pinned = False
                    self._apply(hwnd, panel_rect(scale, pos), "panel", bg)
                    self._outside_since = None

                    self._grace_until = max(self._grace_until, now + EXPAND_GRACE)
                    self._push_meta(scale, pos)
            else:
                self._hover_since = None
            return


        if self._leave_at:
            if not self._leave_force:
                if (_in_rect(cx, cy, panel_rect(scale, pos), 0)
                        or _in_rect(cx, cy, brect, pad) or self._hold or self._pinned):
                    self._cancel_leave()
                    self._outside_since = None
                    return
            if now < self._leave_at:
                return
            self._leave_at = 0.0
            self._leave_force = False
            self._outside_since = None
            self._suppress_until = now + COLLAPSE_COOLDOWN
            self._apply(hwnd, brect, "ball", bg)
            self._push_meta(scale, pos)
            return


        if left_mouse_down():
            prect = panel_rect(scale, pos)
            if _in_rect(cx, cy, prect, 0):
                if cy <= prect[1] + round(PANEL_HEADER_H * scale):
                    if not self._panel_drag:
                        self.begin_panel_drag()
                    return
                if not self._pinned:
                    self.pin_current()
                return
        if self._force_collapse:
            self._force_collapse = False
            self._pinned = False
            self._outside_since = None
            self._suppress_until = now + COLLAPSE_COOLDOWN
            if not self._begin_leave(now, force=True):
                self._apply(hwnd, brect, "ball", bg)
                self._push_meta(scale, pos)
            return

        inside = (_in_rect(cx, cy, panel_rect(scale, pos), 0)
                  or _in_rect(cx, cy, brect, pad))
        if inside or self._hold or self._pinned or left_mouse_down() or now < self._grace_until:
            self._outside_since = None
            return
        if self._outside_since is None:
            self._outside_since = now
            return
        if now - self._outside_since >= LEAVE_DELAY:
            self._outside_since = None
            if self._begin_leave(now, force=False):
                return
            self._suppress_until = now + COLLAPSE_COOLDOWN
            self._apply(hwnd, brect, "ball", bg)
            self._push_meta(scale, pos)

    def _apply(self, hwnd: int, rect: tuple[int, int, int, int], mode: str, bg: str) -> None:
        rect = tuple(int(round(v)) for v in rect)
        if self._geo != rect:
            if window_rect(hwnd) != rect:
                self._resize_transparent(hwnd, rect)
            self._geo = rect
        if self._mode != mode:
            label = "Bong bóng" if mode == "ball" else "Bảng"
            log.info("Dạng cửa sổ → %s %dx%d @%d,%d", label, rect[2], rect[3], rect[0], rect[1])
            self._mode = mode
        style = (mode, bg)
        if style != self._style:

            apply_backdrop(hwnd, "off" if mode == "ball" else bg)
            self._style = style

    @staticmethod
    def _resize_transparent(hwnd: int, rect: tuple[int, int, int, int]) -> None:

        visible = is_window_visible(hwnd)
        if visible:
            show_window(hwnd, SW_HIDE)
        set_window_rect(hwnd, rect)
        if visible:
            show_window(hwnd, SW_SHOWNOACTIVATE)
