
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from . import __version__
from .autostop import (AutoStopConfigError, AutoStopMonitor,
                       apply_updates as apply_autostop_updates,
                       normalize_autostop)
from .demo import DEMO_DEVICE, DemoSession
from .guard import (GUARD_LIMITS, GUARD_PORTS, GuardConfigError, GuardLog, GuardMonitor,
                    apply_updates, normalize_guard)
from .login import LoginManager
from .session import DeviceSession, radio_toggle_sync

log = logging.getLogger("cuktech.manager")

GUARD_LOOP_SEC = 0.2
GUARD_ALIVE_SEC = 2.0
GUARD_HEARTBEAT_SEC = 15.0
GUARD_GAP_MIN_SEC = 90.0
GUARD_LOOP_GAP_SEC = 10.0

PORT_META: dict[str, dict[str, int]] = {
    "c1": {"piid": 1, "bit": 0, "timer_piid": 9},
    "c2": {"piid": 2, "bit": 1, "timer_piid": 10},
    "c3": {"piid": 3, "bit": 2, "timer_piid": 11},
    "a": {"piid": 4, "bit": 3, "timer_piid": 12},
}


WRITABLE_PIIDS: dict[int, tuple[int, int]] = {
    5: (1, 4),
    6: (1, 5),
    8: (0, 1440),
    9: (0, 1440),
    10: (0, 1440),      # C2
    11: (0, 1440),      # C3
    12: (0, 1440),      # A
    13: (0, 1),
    15: (0, 1),
    16: (0, 15),
    19: (0, 1),
    20: (0, 1),
    21: (0, 0xFFFFFFFF),
}

SCENE_ALIASES = {
    "ai": 1, "AI": 1,
    "apple": 2, "eco": 2, "digital": 2, "Hệ sinh thái": 2,
    "single": 3, "Một cổng": 3,
    "balance": 4, "Cân bằng": 4,
}
SCENE_LABELS = {1: "AI thông minh", 2: "Hệ sinh thái", 3: "Một cổng", 4: "Cân bằng"}
SCREEN_LABELS = {1: "5 phút", 2: "10 phút", 3: "30 phút", 4: "Luôn sáng", 5: "1 phút"}


SETTING_KEYS = {
    "scene": 5,
    "screen_timeout": 6,
    "language": 13,
    "usb_a_low_current": 15,
    "idle_screen": 19,
    "orientation_lock": 20,
}

DEFAULT_UI = {
    "always_on_top": True,
    "auto_start": False,
    "background": "clear",
    "dock_ball": True,
    "ball_pos": None,
    "offline_notify": True,
    "auto_connect": True,
}
UI_ENUMS = {"background": ("solid", "clear", "blur")}
UI_BALL_DOCKS = ("", "left", "right", "top", "bottom")


def normalize_ball_pos(raw: Any) -> Optional[dict]:

    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ApiError("ball_pos phải là đối tượng hoặc null")
    dock = raw.get("dock", "")
    if dock not in UI_BALL_DOCKS:
        raise ApiError("ball_pos.dock chỉ nhận left / right / top / bottom / rỗng")
    out: dict = {"dock": dock}
    for k in ("x", "y"):
        v = raw.get(k)
        if isinstance(v, bool):
            raise ApiError(f"ball_pos.{k} phải là số")
        try:
            f = float(v)
        except (TypeError, ValueError):
            raise ApiError(f"ball_pos.{k} phải là số") from None
        if f != f or not (-2000.0 <= f <= 8000.0):
            raise ApiError(f"ball_pos.{k} ngoài phạm vi")
        out[k] = round(f, 1)
    return out


class ApiError(Exception):


    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def decode_protocol_switches(v: int) -> dict:

    v = int(v or 0)
    return {
        "c1": {"pd": bool(v & (1 << 0)), "pps": bool(v & (1 << 1)), "ufcs": bool(v & (1 << 2))},
        "c2": {"pd": bool(v & (1 << 8)), "pps": bool(v & (1 << 9)), "ufcs": bool(v & (1 << 10))},
        "c3": {"scp": bool(v & (1 << 17)), "ufcs": bool(v & (1 << 16))},
        "a": {"scp": bool(v & (1 << 25)), "ufcs": bool(v & (1 << 24))},
    }


def _device_id_for(cfg: dict) -> str:
    raw = cfg.get("mac") or cfg.get("did") or cfg.get("name") or "device"
    return "dev_" + re.sub(r"[^a-z0-9]", "", str(raw).lower())[:16]


class DeviceManager:
    def __init__(self, home: Path, demo: bool = False):
        self.home = Path(home)
        self.home.mkdir(parents=True, exist_ok=True)
        self.config_path = self.home / "config.json"
        self.demo = bool(demo or os.environ.get("CUKTECH_WIDGET_DEMO") == "1")
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self.devices: list[dict] = []
        self.ui: dict = dict(DEFAULT_UI)
        self.sessions: dict[str, Any] = {}
        self.threads: dict[str, threading.Thread] = {}
        self.paused: set[str] = set()
        self._login: Optional[LoginManager] = None
        self._started = False

        self._guard = GuardMonitor()
        self._guard_stop = threading.Event()
        self._guard_thread: Optional[threading.Thread] = None
        self._guard_beat: float = 0.0
        self._autostop = AutoStopMonitor()
        self._conn_state: dict[str, dict] = {}
        self._notifier: Optional[Callable[[str, str], None]] = None
        self._data_dir = self.home / "data"
        self._conn_path = self._data_dir / "conn.json"
        self._guard_log = GuardLog(self._data_dir / "guard-events.csv")
        self._guard_gap: Optional[dict] = None
        self._hb_path = self._data_dir / "guard-heartbeat.json"
        self._hb_last = 0.0
        self._last_loop_ts = 0.0

        if self.demo:
            self.devices = [dict(DEMO_DEVICE)]
            self._write_lock = threading.Lock()
        else:
            self._load()
            self._load_persisted()
        self._load_guard_history()
        if not self.demo:
            self._guard_gap = self._read_guard_gap()
        self._login = LoginManager(on_ready=self._on_login_ready)

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    def _load(self) -> None:
        if not self.config_path.exists():
            return
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            log.warning("Đọc config.json thất bại: %s", exc)
            return
        ui = raw.get("ui") if isinstance(raw.get("ui"), dict) else {}
        loaded: dict = {}
        for k, dv in DEFAULT_UI.items():
            if k not in ui:
                continue
            v = ui[k]
            if k == "ball_pos":
                try:
                    loaded[k] = normalize_ball_pos(v)
                except ApiError:
                    pass
            elif k in UI_ENUMS:
                if isinstance(v, str) and v in UI_ENUMS[k]:
                    loaded[k] = v
            else:
                loaded[k] = bool(v)
        self.ui = {**DEFAULT_UI, **loaded}
        devs = raw.get("devices")
        if isinstance(devs, list):
            self.devices = [d for d in devs if isinstance(d, dict) and d.get("mac") and d.get("token")]
        elif raw.get("mac") and raw.get("token"):

            self.devices = [raw]
        for d in self.devices:
            d.setdefault("id", _device_id_for(d))
        self._dedupe_ids()

    def _dedupe_ids(self) -> None:
        seen: set[str] = set()
        for d in self.devices:
            base = d.get("id") or _device_id_for(d)
            did = base
            n = 2
            while did in seen:
                did = f"{base}_{n}"
                n += 1
            d["id"] = did
            seen.add(did)

    def _save(self) -> None:
        if self.demo:
            return
        payload = {"version": 1, "devices": self.devices, "ui": self.ui}
        tmp = self.config_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.config_path)

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    def _write_json(self, path: Path, payload: dict) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except Exception as exc:  # noqa: BLE001
            log.warning("Ghi %s thất bại: %s", path.name, exc)

    def _load_persisted(self) -> None:

        try:
            raw = json.loads(self._conn_path.read_text(encoding="utf-8"))
            devs = raw.get("devices") if isinstance(raw, dict) else None
            if isinstance(devs, dict):
                for dev_id, d in devs.items():
                    if not isinstance(dev_id, str) or not isinstance(d, dict):
                        continue
                    try:
                        ts = lambda k: (float(d[k]) if isinstance(d.get(k), (int, float)) else None)  # noqa: E731
                        self._conn_state[dev_id] = {
                            "phase": None,
                            "ever_ready": bool(d.get("ever_ready", False)),
                            "down": False,
                            "auth": False,
                            "drops": max(0, int(d.get("drops", 0) or 0)),
                            "reconnects": max(0, int(d.get("reconnects", 0) or 0)),
                            "auth_failures": max(0, int(d.get("auth_failures", 0) or 0)),
                            "last_drop_ts": ts("last_drop_ts"),
                            "last_ready_ts": ts("last_ready_ts"),
                            "last_auth_ts": ts("last_auth_ts"),
                            "last_detail": str(d.get("last_detail") or "")[:120],
                        }
                    except (TypeError, ValueError):
                        continue
        except FileNotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001
            log.warning("Đọc conn.json thất bại: %s", exc)

    def _save_conn_stats(self) -> None:
        if self.demo:
            return
        with self._lock:
            devices = {
                dev_id: {k: st.get(k) for k in (
                    "ever_ready", "drops", "reconnects", "auth_failures",
                    "last_drop_ts", "last_ready_ts", "last_auth_ts", "last_detail")}
                for dev_id, st in self._conn_state.items()
            }
        self._write_json(self._conn_path, {"version": 1, "devices": devices})

    def _conn_view(self, dev_id: str) -> dict:

        with self._lock:
            st = self._conn_state.get(dev_id) or {}
            return {
                "drops": int(st.get("drops", 0) or 0),
                "reconnects": int(st.get("reconnects", 0) or 0),
                "auth_failures": int(st.get("auth_failures", 0) or 0),
                "down": bool(st.get("down", False)),
                "auth": bool(st.get("auth", False)),
                "ever_ready": bool(st.get("ever_ready", False)),
                "last_drop_ts": st.get("last_drop_ts"),
                "last_ready_ts": st.get("last_ready_ts"),
                "last_auth_ts": st.get("last_auth_ts"),
                "last_detail": st.get("last_detail") or "",
            }

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    def _load_guard_history(self) -> None:

        try:
            rows = self._guard_log.read_all()
        except Exception as exc:  # noqa: BLE001
            log.warning("Khôi phục lịch sử chống quá áp thất bại: %s", exc)
            return
        if not rows:
            return
        by_dev: dict[str, list[dict]] = {}
        for r in rows:
            did = str(r.get("device_id") or "")
            if not did:
                continue
            ev = {k: r[k] for k in ("seq", "ts", "port", "voltage", "current", "elapsed", "ok", "error")
                  if k in r}
            if "snapshot" in r:
                ev["snapshot"] = r["snapshot"]
            by_dev.setdefault(did, []).append(ev)
        for did, evs in by_dev.items():
            trips = sum(1 for e in evs if e.get("ok"))
            seq = max((int(e.get("seq") or 0) for e in evs), default=0)
            self._guard.restore(did, evs, trips=trips, seq=seq)
        log.info("Đã khôi phục lịch sử chống quá áp từ %s: %d thiết bị / %d dòng",
                 self._guard_log.path.name, len(by_dev), len(rows))

    def _write_guard_heartbeat(self, force: bool = False) -> None:

        if self.demo:
            return
        now = time.time()
        if not force and now - self._hb_last < GUARD_HEARTBEAT_SEC:
            return
        self._hb_last = now
        self._write_json(self._hb_path, {"ts": round(now, 1), "version": __version__, "pid": os.getpid()})

    def _read_guard_gap(self) -> Optional[dict]:

        try:
            raw = json.loads(self._hb_path.read_text(encoding="utf-8"))
            last = float(raw.get("ts") or 0)
        except Exception:  # noqa: BLE001
            return None
        if last <= 0:
            return None
        now = time.time()
        gap = now - last
        if gap < GUARD_GAP_MIN_SEC or not self.guard_armed():
            return None
        return {"from_ts": round(last, 1), "to_ts": round(now, 1), "seconds": int(round(gap))}

    def guard_armed(self) -> bool:

        if self.demo:
            return False
        with self._lock:
            return any(bool(normalize_guard(d.get("guard")).get("enabled")) and not d.get("demo")
                       for d in self.devices)

    def guard_gap(self) -> Optional[dict]:

        return dict(self._guard_gap) if self._guard_gap else None

    def guard_log(self, dev_id: str, limit: int = 50) -> list[dict]:

        with self._lock:
            self._get_device(dev_id)
        return self._guard_log.recent(dev_id, int(limit))

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
        for d in list(self.devices):
            if not self.ui.get("auto_connect", True):
                self.paused.add(d["id"])  # chờ người dùng bấm Kết nối
                continue
            try:
                self.start_session(d["id"])
            except Exception as exc:  # noqa: BLE001
                log.warning("Khởi động phiên thiết bị %s thất bại: %s", d.get("name"), exc)
        self._guard_stop.clear()
        self._guard_beat = time.time()
        self._write_guard_heartbeat(force=True)
        gt = threading.Thread(target=self._guard_loop, name="port-guard", daemon=True)
        self._guard_thread = gt
        gt.start()
        log.info("Luồng giám sát quá áp đã chạy (chu kỳ %.1fs)", GUARD_LOOP_SEC)

    def shutdown(self) -> None:
        self._guard_stop.set()
        gt, self._guard_thread = self._guard_thread, None
        if gt is not None and gt.is_alive() and gt is not threading.current_thread():
            gt.join(timeout=1.5)
        self._write_guard_heartbeat(force=True)
        with self._lock:
            sessions = list(self.sessions.values())
            self.sessions.clear()
            self.threads.clear()
        for sess in sessions:
            try:
                sess.request_stop()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    def _get_device(self, dev_id: str) -> dict:
        for d in self.devices:
            if d.get("id") == dev_id:
                return d
        raise ApiError(f"Không có thiết bị:{dev_id}", 404)

    def _new_session(self, dev: dict):
        if self.demo or dev.get("demo"):
            return DemoSession(dev)
        return DeviceSession(dev)

    def start_session(self, dev_id: str) -> None:

        with self._lock:
            dev = self._get_device(dev_id)
            self.paused.discard(dev_id)
            old = self.sessions.pop(dev_id, None)
            old_t = self.threads.pop(dev_id, None)
            if old is not None:
                try:
                    old.request_stop()
                except Exception:  # noqa: BLE001
                    pass

            if old_t is not None and old_t.is_alive() and old_t is not threading.current_thread():
                old_t.join(timeout=2.5)
            sess = self._new_session(dev)
            t = threading.Thread(target=sess.start, name=f"ble-{dev_id}", daemon=True)
            self.sessions[dev_id] = sess
            self.threads[dev_id] = t
            t.start()
        log.info("Đã mở phiên thiết bị: %s (%s)", dev.get("name"), dev.get("mac"))

    def stop_session(self, dev_id: str, pause: bool = True, join_timeout: float = 0.8) -> None:
        with self._lock:
            self._get_device(dev_id)
            if pause:
                self.paused.add(dev_id)
            old = self.sessions.pop(dev_id, None)
            t = self.threads.pop(dev_id, None)
        if old is not None:
            try:
                old.request_stop()
            except Exception:  # noqa: BLE001
                pass
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=join_timeout)

    def connect(self, dev_id: str) -> dict:
        self.start_session(dev_id)
        time.sleep(0.1)
        return self.snapshot(dev_id)

    def disconnect(self, dev_id: str) -> dict:
        self.stop_session(dev_id, pause=True)
        return self.snapshot(dev_id)

    def reconnect(self, dev_id: str) -> dict:
        self.start_session(dev_id)
        time.sleep(0.1)
        return self.snapshot(dev_id)

    def radio_reset(self) -> None:
        if self.demo:
            raise ApiError("Demo không hỗ trợ đặt lại Bluetooth", 400)
        threading.Thread(target=lambda: _safe_radio_reset(), name="radio-reset", daemon=True).start()

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    def add_device(self, cfg: dict, connect: bool = True) -> str:
        mac = str(cfg.get("mac") or "").strip().upper()
        token = str(cfg.get("token") or "").strip().lower()
        if not re.fullmatch(r"([0-9A-F]{2}:){5}[0-9A-F]{2}", mac):
            raise ApiError("Địa chỉ MAC phải có dạng AA:BB:CC:DD:EE:FF")
        if not re.fullmatch(r"[0-9a-f]{24}", token):
            raise ApiError("token phải gồm 24 ký tự hex (12 byte)")
        ble_key = str(cfg.get("ble_key") or "").strip().lower()
        if ble_key and not re.fullmatch(r"[0-9a-f]{32}", ble_key):
            raise ApiError("ble_key phải gồm 32 ký tự hex (16 byte)")
        with self._lock:
            existing = next((d for d in self.devices
                             if d.get("mac", "").upper() == mac or
                             (cfg.get("did") and d.get("did") == cfg.get("did"))), None)
            if existing is not None:
                existing.update({k: v for k, v in {
                    "name": cfg.get("name") or existing.get("name") or "CUKTECH 10U",
                    "model": cfg.get("model") or existing.get("model", ""),
                    "mac": mac, "token": token, "did": cfg.get("did") or existing.get("did", ""),
                }.items() if v is not None})
                if ble_key:
                    existing["ble_key"] = ble_key
                dev_id = existing["id"]
                log.info("Cập nhật thiết bị: %s (%s)", existing.get("name"), dev_id)
            else:
                dev = {
                    "id": _device_id_for({"mac": mac, "did": cfg.get("did")}),
                    "name": cfg.get("name") or "CUKTECH 10U",
                    "model": cfg.get("model") or "",
                    "mac": mac,
                    "token": token,
                    "ble_key": ble_key,
                    "did": cfg.get("did") or "",
                }

                if any(d["id"] == dev["id"] for d in self.devices):
                    dev["id"] = f"{dev['id']}_{int(time.time()) % 10000}"
                self.devices.append(dev)
                dev_id = dev["id"]
                log.info("Thêm thiết bị: %s (%s)", dev.get("name"), dev_id)
            self._save()
        if connect and self._started:
            self.start_session(dev_id)
        return dev_id

    def remove_device(self, dev_id: str) -> None:
        if self.demo:
            raise ApiError("Không xoá được thiết bị demo", 400)
        self.stop_session(dev_id, pause=True)
        with self._lock:
            self._get_device(dev_id)
            self.devices = [d for d in self.devices if d["id"] != dev_id]
            self.paused.discard(dev_id)
            self._save()
        self._guard.forget(dev_id)
        self._autostop.forget(dev_id)
        with self._lock:
            self._conn_state.pop(dev_id, None)
        self._save_conn_stats()

    def rename_device(self, dev_id: str, name: str) -> None:
        name = str(name or "").strip()[:40]
        if not name:
            raise ApiError("Tên không được trống")
        with self._lock:
            dev = self._get_device(dev_id)
            dev["name"] = name
            self._save()
            sess = self.sessions.get(dev_id)
            if sess is not None and isinstance(sess.device_info, dict):
                sess.device_info["name"] = name

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    @staticmethod
    def _human_gap(sec: float) -> str:
        n = max(0, int(sec))
        if n < 60:
            return f"{n} giây"
        if n < 3600:
            return f"{n // 60} phút"
        if n < 86400:
            return f"{n / 3600:.1f} giờ"
        return f"{n / 86400:.1f} ngày"

    def _handle_loop_gap(self, prev_ts: float, now_ts: float) -> None:

        gap_sec = max(0.0, float(now_ts) - float(prev_ts))
        if gap_sec < GUARD_GAP_MIN_SEC:
            log.info("Chu kỳ giám sát hơi dài %.1fs (dưới ngưỡng báo %.0fs)", gap_sec, GUARD_GAP_MIN_SEC)
            return

        if not self.guard_armed():
            log.info("Giám sát gián đoạn %.0f giây nhưng không thiết bị nào bật bảo vệ, bỏ qua cảnh báo", gap_sec)
            return
        gap = {
            "from_ts": round(float(prev_ts), 1),
            "to_ts": round(float(now_ts), 1),
            "seconds": int(round(gap_sec)),
            "during": "runtime",
        }
        with self._lock:
            self._guard_gap = gap
        log.warning("Giám sát quá áp gián đoạn %.0f giây (%s → %s; máy ngủ/treo?), thời gian đó không có tự ngắt",
                    gap_sec, time.strftime("%H:%M:%S", time.localtime(prev_ts)),
                    time.strftime("%H:%M:%S", time.localtime(now_ts)))
        self._notify("Cảnh báo chống quá áp ngoại tuyến",
                     f"Giám sát gián đoạn {self._human_gap(gap_sec)}(có thể máy ngủ/treo), thời gian đó củ sạc không có tự ngắt bảo vệ")

    def _guard_loop(self) -> None:
        self._guard_beat = time.time()
        self._last_loop_ts = self._guard_beat
        while not self._guard_stop.wait(GUARD_LOOP_SEC):
            now = time.time()
            prev, self._last_loop_ts = self._last_loop_ts, now
            if prev > 0 and now - prev >= GUARD_LOOP_GAP_SEC:
                try:
                    self._handle_loop_gap(prev, now)
                except Exception:  # noqa: BLE001
                    log.exception("Lỗi xử lý gián đoạn giám sát")
            self._guard_beat = now
            self._write_guard_heartbeat()
            try:
                self._guard_tick()
            except Exception:  # noqa: BLE001
                log.exception("Lỗi giám sát quá áp")

    def _guard_tick(self) -> None:

        now = time.monotonic()
        with self._lock:
            ids = [d["id"] for d in self.devices]
        for dev_id in ids:
            try:
                with self._lock:
                    dev = self._get_device(dev_id)
                    cfg = normalize_guard(dev.get("guard"))
                    as_cfg = normalize_autostop(dev.get("auto_stop"))
                phase, detail, sess = self._phase_of(dev_id)
                self._track_connection(dev_id, phase, detail)
                if sess is None or phase != "ready":

                    self._guard.tick(dev_id, cfg, phase, None, {}, now)
                    self._autostop.tick(dev_id, as_cfg, phase, None, {}, now)
                    continue
                props = dict(sess.props)
                ports = dict(sess.ports)
                mask = props.get(16)
                fw = str((getattr(sess, "device_info", None) or {}).get("fw") or "")
                trips = self._guard.tick(dev_id, cfg, phase, mask, ports, now)
                for trip in trips:

                    trip["snapshot"] = self._guard_snapshot(dev, cfg, mask, ports, fw)
                    threading.Thread(
                        target=self._guard_trip, args=(dev_id, trip),
                        name=f"guard-trip-{dev_id}-{trip['port']}", daemon=True,
                    ).start()
                atrips = self._autostop.tick(dev_id, as_cfg, phase, mask, ports, now)
                for trip in atrips:
                    threading.Thread(
                        target=self._autostop_trip, args=(dev_id, trip),
                        name=f"autostop-{dev_id}-{trip['port']}", daemon=True,
                    ).start()
            except ApiError:
                continue
            except Exception:  # noqa: BLE001
                log.exception("Lỗi giám sát quá áp %s", dev_id)

    def _guard_snapshot(self, dev: dict, cfg: dict, mask: Any, ports_raw: dict,
                        fw: str = "") -> dict:

        ports: dict[str, dict] = {}
        for name, meta in PORT_META.items():
            d = ports_raw.get(meta["piid"]) or {}
            ports[name] = {
                "voltage": round(float(d.get("voltage") or 0.0), 1),
                "current": round(float(d.get("current") or 0.0), 1),
                "power": round(float(d.get("power") or 0.0), 1),
                "protocol": d.get("protocol") or "idle",
                "enabled": bool(isinstance(mask, int) and ((mask >> meta["bit"]) & 1)),
            }
        return {
            "device": str(dev.get("name") or ""),
            "firmware": str(fw or ""),
            "guard": dict(cfg),
            "ports_mask": int(mask) if isinstance(mask, int) else None,
            "ports": ports,
        }

    def _track_connection(self, dev_id: str, phase: str, detail: str = "") -> None:

        now = time.time()
        actions: list[tuple] = []
        save = False
        with self._lock:
            st = self._conn_state.get(dev_id)
            if st is None:
                st = {"phase": None, "ever_ready": False, "down": False, "auth": False,
                      "drops": 0, "reconnects": 0, "auth_failures": 0,
                      "last_drop_ts": None, "last_ready_ts": None, "last_auth_ts": None,
                      "last_detail": ""}
                self._conn_state[dev_id] = st
            if st["phase"] == phase:
                return
            st["phase"] = phase
            try:
                dev = self._get_device(dev_id)
                name = dev.get("name") or "Củ sạc"
                guard_on = bool(normalize_guard(dev.get("guard")).get("enabled"))
            except ApiError:
                name, guard_on = "Củ sạc", False
            if phase == "ready":
                if st["ever_ready"] and (st["down"] or st["auth"]):
                    if st["down"]:
                        st["reconnects"] = int(st.get("reconnects", 0)) + 1
                    st["down"] = False
                    st["auth"] = False
                    st["last_ready_ts"] = now
                    st["last_detail"] = str(detail or "")[:120]
                    if guard_on:
                        actions.append(("warn", f"Bluetooth đã kết nối lại (chống quá áp khôi phục):{name} ({dev_id})"))
                        actions.append(("notify", "Chống quá áp đã khôi phục", f"{name} đã kết nối lại Bluetooth, tự ngắt bảo vệ đã hoạt động"))
                    else:
                        actions.append(("warn", f"Bluetooth đã kết nối lại:{name} ({dev_id})"))
                        actions.append(("notify", "Đã kết nối lại", f"{name} đã kết nối lại Bluetooth"))
                else:
                    st["last_ready_ts"] = now
                st["ever_ready"] = True
                save = True
            elif phase == "reconnecting":
                if st["ever_ready"] and not st["down"]:
                    st["down"] = True
                    st["drops"] = int(st.get("drops", 0)) + 1
                    st["last_drop_ts"] = now
                    st["last_detail"] = str(detail or "")[:120]
                    if guard_on:
                        actions.append(("warn", f"Mất Bluetooth (chống quá áp ngoại tuyến):{name} ({dev_id}){detail or 'Đang tự kết nối lại'}"))
                        actions.append(("notify", "Chống quá áp ngoại tuyến", f"{name} mất Bluetooth, tự ngắt bảo vệ tạm dừng, đang tự kết nối lại…"))
                    else:
                        actions.append(("warn", f"Mất Bluetooth:{name} ({dev_id}){detail or 'Đang tự kết nối lại'}"))
                        actions.append(("notify", "Mất kết nối", f"{name} mất Bluetooth, đang tự kết nối lại…"))
                    save = True
            elif phase == "auth_failed":
                if st["ever_ready"] and not st["auth"]:
                    st["auth"] = True
                    st["auth_failures"] = int(st.get("auth_failures", 0)) + 1
                    st["last_auth_ts"] = now
                    st["last_detail"] = str(detail or "")[:120]
                    if guard_on:
                        actions.append(("error", f"Xác thực Bluetooth lỗi (chống quá áp ngoại tuyến):{name} ({dev_id}){detail}"))
                        actions.append(("notify", "Chống quá áp ngoại tuyến", f"{name} xác thực lỗi, không dùng được tự ngắt bảo vệ:{detail or 'Token có thể hết hạn'}; hãy xoá rồi quét QR thêm lại"))
                    else:
                        actions.append(("error", f"Xác thực Bluetooth lỗi:{name} ({dev_id}){detail}"))
                        actions.append(("notify", "Lỗi kết nối", f"{name} xác thực lỗi: token có thể đã hết hạn, hãy xoá rồi quét QR thêm lại"))
                    save = True
            elif phase in ("paused", "stopped", "login"):

                if st["down"] or st["auth"]:
                    st["down"] = False
                    st["auth"] = False
                    save = True
        if save:
            self._save_conn_stats()
        for act in actions:
            if act[0] == "warn":
                log.warning("%s", act[1])
            elif act[0] == "error":
                log.error("%s", act[1])
            else:
                self._notify(act[1], act[2])

    def _guard_trip(self, dev_id: str, trip: dict) -> None:

        port = str(trip.get("port") or "")
        ok, err = False, ""
        try:
            self.set_port(dev_id, port, False)
            ok = True
        except ApiError as exc:
            err = exc.message
        except Exception as exc:  # noqa: BLE001
            err = str(exc)
        snapshot = trip.get("snapshot") if isinstance(trip.get("snapshot"), dict) else None
        ev = self._guard.finish_trip(
            dev_id, port, ok, err,
            trip.get("voltage", 0.0), trip.get("current", 0.0), trip.get("elapsed", 0.0),
            snapshot=snapshot,
        )
        try:
            with self._lock:
                dev_name = self._get_device(dev_id).get("name") or ""
        except ApiError:
            dev_name = ""
        self._guard_log.append(
            ev, device_id=dev_id, device=dev_name,
            firmware=str((snapshot or {}).get("firmware") or ""), snapshot=snapshot,
        )
        if ok:
            log.warning("Quá áp → đã tự ngắt %s cổng %s (%sV / %sA trong %ss, seq=%d)",
                        dev_id, port.upper(), ev["voltage"], ev["current"], ev["elapsed"], ev["seq"])
            self._notify("Chống quá áp", f"{port.upper()} (cổng) {ev['voltage']}V / {ev['current']}A, đã tự ngắt")
        else:
            log.error("Quá áp → ngắt %s cổng %s thất bại: %s (seq=%d)",
                      dev_id, port.upper(), err, ev["seq"])
            self._notify("Chống quá áp", f"{port.upper()} (cổng) ngắt thất bại:{err or 'Thiết bị không phản hồi'}")

    def _autostop_trip(self, dev_id: str, trip: dict) -> None:

        port = str(trip.get("port") or "")
        ok, err = False, ""
        try:
            self.set_port(dev_id, port, False)
            ok = True
        except ApiError as exc:
            err = exc.message
        except Exception as exc:  # noqa: BLE001
            err = str(exc)
        ev = self._autostop.finish_trip(
            dev_id, port, ok, err,
            trip.get("voltage", 0.0), trip.get("current", 0.0), trip.get("elapsed", 0.0),
        )
        mins = ev["elapsed"] / 60.0
        if ok:
            log.warning("Sạc đầy → đã tự ngắt %s cổng %s (%sV / %sA không tải %.1f phút, seq=%d)",
                        dev_id, port.upper(), ev["voltage"], ev["current"], mins, ev["seq"])
            self._notify("Tự dừng khi đầy",
                         f"{port.upper()} (cổng) đã sạc đầy ({ev['voltage']}V / {ev['current']}A trong {mins:.1f} phút), đã tự ngắt")
        else:
            log.error("Sạc đầy → ngắt %s cổng %s thất bại: %s (seq=%d)",
                      dev_id, port.upper(), err, ev["seq"])
            self._notify("Tự dừng khi đầy", f"{port.upper()} (cổng) tự ngắt thất bại:{err or 'Thiết bị không phản hồi'}")

    def _notify(self, title: str, message: str) -> None:

        fn = self._notifier
        if fn is None:
            return
        if "ngoại tuyến" in title and not self.ui.get("offline_notify", True):
            return  # người dùng đã tắt thông báo ngoại tuyến
        try:
            fn(title, message)
        except Exception as exc:  # noqa: BLE001
            log.debug("Gửi thông báo thất bại: %s", exc)

    def set_notifier(self, fn: Optional[Callable[[str, str], None]]) -> None:
        self._notifier = fn

    def update_guard(self, dev_id: str, updates: Any) -> dict:

        with self._lock:
            dev = self._get_device(dev_id)
            cur = normalize_guard(dev.get("guard"))
            try:
                cfg = apply_updates(cur, updates)
            except GuardConfigError as exc:
                raise ApiError(str(exc)) from None
            dev["guard"] = cfg
            self._save()
        self._guard.drop_pending(dev_id)
        log.info("Đã cập nhật cấu hình chống quá áp: %s %s", dev.get("name"), cfg)
        return self.snapshot(dev_id)

    def update_auto_stop(self, dev_id: str, updates: Any) -> dict:

        with self._lock:
            dev = self._get_device(dev_id)
            cur = normalize_autostop(dev.get("auto_stop"))
            try:
                cfg = apply_autostop_updates(cur, updates)
            except AutoStopConfigError as exc:
                raise ApiError(str(exc)) from None
            dev["auto_stop"] = cfg
            self._save()
        self._autostop.drop_pending(dev_id)
        log.info("Đã cập nhật cấu hình tự dừng khi đầy: %s %s", dev.get("name"), cfg)
        return self.snapshot(dev_id)

    def simulate_guard(self, dev_id: str, port: Any, voltage: Any = 20.0,
                       current: Any = 0.0, seconds: Any = 8.0) -> dict:

        if not self.demo:
            raise ApiError("Chỉ giả lập được ở chế độ demo (--demo), máy thật không nhận số giả", 400)
        port_s = str(port or "").lower()
        if port_s not in PORT_META:
            raise ApiError("Cổng chỉ nhận c1 / c2 / c3 / a")
        def _num(val, name, lo, hi):
            try:
                f = float(val)
            except (TypeError, ValueError):
                raise ApiError(f"{name} phải là số") from None
            if isinstance(val, bool) or not (lo <= f <= hi):
                raise ApiError(f"{name} ngoài phạm vi {lo}~{hi}")
            return f
        v = _num(voltage, "voltage", 0.0, 25.0)
        a = _num(current, "current", 0.0, 10.0)
        sec = _num(seconds, "seconds", 1.0, 60.0)
        phase, detail, sess = self._phase_of(dev_id)
        if sess is None or phase != "ready" or not hasattr(sess, "simulate"):
            raise ApiError(f"Phiên demo chưa sẵn sàng ({phase}{(': ' + detail) if detail else ''})", 409)
        bit = 1 << PORT_META[port_s]["bit"]
        if not (int(sess.props.get(16, 0)) & bit):
            self.set_port(dev_id, port_s, True)
        sess.simulate(port_s, v, a, sec)
        log.info("Demo: đã giả lập cổng %s %.1fV / %.1fA (%.0fs)", port_s.upper(), v, a, sec)
        return self.snapshot(dev_id)

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    def _phase_of(self, dev_id: str) -> tuple[str, str, Any]:
        with self._lock:
            sess = self.sessions.get(dev_id)
            paused = dev_id in self.paused
        if sess is None:
            return ("paused" if paused else "stopped"), ("Đã ngắt" if paused else "Chưa chạy"), None
        return sess.phase, getattr(sess, "phase_detail", ""), sess

    def snapshot(self, dev_id: str) -> dict:
        with self._lock:
            dev = self._get_device(dev_id)
        phase, detail, sess = self._phase_of(dev_id)
        props: dict[int, Any] = {}
        ports_raw: dict[int, dict] = {}
        device_info: dict[str, str] = {}
        if sess is not None:
            try:
                props = dict(sess.props)
            except Exception:  # noqa: BLE001
                props = {}
            try:
                ports_raw = dict(sess.ports)
            except Exception:  # noqa: BLE001
                ports_raw = {}
            try:
                device_info = dict(sess.device_info)
            except Exception:  # noqa: BLE001
                device_info = {}

        mask = props.get(16)
        if not isinstance(mask, int):
            mask = 0x0F
        ports: dict[str, dict] = {}
        for name, meta in PORT_META.items():
            d = ports_raw.get(meta["piid"]) or {}
            enabled = bool((mask >> meta["bit"]) & 1)
            v = round(float(d.get("voltage") or 0.0), 1)
            a = round(float(d.get("current") or 0.0), 1)
            p = round(float(d.get("power") or 0.0), 1)
            cd = props.get(meta["timer_piid"])
            ports[name] = {
                "name": name.upper(),
                "piid": meta["piid"],
                "voltage": v,
                "current": a,
                "power": p,
                "active": bool(d.get("active")),
                "protocol": d.get("protocol") or "idle",
                "enabled": enabled,
                "countdown": int(cd) if isinstance(cd, int) else 0,
            }
        total = round(sum(p["power"] for p in ports.values() if p["enabled"]), 1)

        def pget(piid: int):
            val = props.get(piid)
            return val if isinstance(val, int) else None

        settings = {
            "scene": pget(5),
            "scene_label": SCENE_LABELS.get(pget(5)),
            "screen_timeout": pget(6),
            "screen_timeout_label": SCREEN_LABELS.get(pget(6)),
            "language": pget(13),
            "usb_a_low_current": pget(15),
            "idle_screen": pget(19),
            "orientation_lock": pget(20),
            "countdown_setting": pget(8),
            "ports_mask": mask,
            "protocol_extend": pget(21),
            "protocol_switches": decode_protocol_switches(pget(21) or 0),
        }
        guard_cfg = normalize_guard(dev.get("guard"))
        guard = {**guard_cfg, **self._guard.view(dev_id, guard_cfg, phase)}
        beat_age = (time.time() - self._guard_beat) if self._guard_beat else None
        guard["alive"] = bool(beat_age is not None and beat_age < GUARD_ALIVE_SEC)
        guard["heartbeat_age"] = round(beat_age, 1) if beat_age is not None else None
        guard["log_file"] = str(self._guard_log.path)
        guard["log_total"] = self._guard_log.count(dev_id)
        as_cfg = normalize_autostop(dev.get("auto_stop"))
        auto_stop = {**as_cfg, **self._autostop.view(dev_id, as_cfg, phase)}
        auto_stop["alive"] = guard["alive"]
        auto_stop["heartbeat_age"] = guard["heartbeat_age"]
        return {
            "id": dev_id,
            "name": dev.get("name") or "CUKTECH 10U",
            "model": device_info.get("model") or dev.get("model", ""),
            "mac": dev.get("mac", ""),
            "did": dev.get("did", ""),
            "demo": bool(self.demo or dev.get("demo")),
            "phase": phase,
            "detail": detail or "",
            "connected": phase == "ready",
            "paused": phase == "paused",
            "firmware": device_info.get("fw") or "",
            "total_power": total if phase == "ready" else 0.0,
            "ports": ports,
            "settings": settings,
            "guard": guard,
            "auto_stop": auto_stop,
            "conn": self._conn_view(dev_id),
            "props": {str(k): v for k, v in props.items()},
            "updated_at": time.time(),
        }

    def overview(self) -> dict:
        with self._lock:
            ids = [d["id"] for d in self.devices]
        return {
            "version": __version__,
            "demo": self.demo,
            "ui": dict(self.ui),
            "devices": [self.snapshot(i) for i in ids],
            "login": self._login.status() if self._login is not None else {},
            "guard_gap": self.guard_gap(),
        }

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    def _validate_piid(self, piid: Any, value: Any) -> tuple[int, int]:
        try:
            piid_i = int(piid)
        except (TypeError, ValueError):
            raise ApiError("PIID phải là số nguyên") from None
        if piid_i not in WRITABLE_PIIDS:
            raise ApiError(f"Không được ghi PIID {piid_i}(ghi được:{sorted(WRITABLE_PIIDS)})")
        lo, hi = WRITABLE_PIIDS[piid_i]
        if isinstance(value, bool):

            if hi > 1:
                raise ApiError(f"PIID {piid_i} phải có value là số nguyên (0~{hi})")
            return piid_i, int(value)
        if not isinstance(value, (int, float, str)):
            raise ApiError("value phải là số nguyên")
        try:
            val_i = int(value)
        except (TypeError, ValueError):
            raise ApiError("value phải là số nguyên") from None
        if isinstance(value, float) and value != val_i:
            raise ApiError("value phải là số nguyên")
        if not (lo <= val_i <= hi):
            raise ApiError(f"PIID {piid_i} có value ngoài phạm vi {lo}~{hi}")
        return piid_i, val_i

    def _run_write(self, dev_id: str, coro_factory, timeout: float = 25.0) -> dict:

        with self._write_lock:
            phase, detail, sess = self._phase_of(dev_id)
            if sess is None or phase != "ready" or sess.loop is None:
                hint = {"paused": "Đã ngắt, hãy kết nối trước", "connecting": "Đang kết nối", "authenticating": "Đang xác thực",
                        "reconnecting": "Đang kết nối lại"}.get(phase, phase)
                raise ApiError(f"Thiết bị chưa sẵn sàng ({hint}{(': ' + detail) if detail else ''})", 409)
            try:
                fut = asyncio.run_coroutine_threadsafe(coro_factory(sess), sess.loop)
            except RuntimeError as exc:
                raise ApiError(f"Không dùng được phiên thiết bị:{exc}", 409) from None
            try:
                resp = fut.result(timeout=timeout)
            except concurrent.futures.TimeoutError:
                raise ApiError("Quá thời gian, sẽ tự kết nối lại", 504) from None
            except Exception as exc:  # noqa: BLE001
                raise ApiError(f"Ghi thất bại:{exc}", 502) from None
            if resp is None:
                raise ApiError("Thiết bị không phản hồi", 502)
        return self.snapshot(dev_id)

    def set_prop(self, dev_id: str, piid: Any, value: Any) -> dict:
        piid_i, val_i = self._validate_piid(piid, value)

        async def _do(sess):
            return await sess.set_prop(piid_i, val_i)

        return self._run_write(dev_id, _do)

    def set_port(self, dev_id: str, port: str, on: Any) -> dict:
        port = str(port or "").lower()
        if port not in PORT_META:
            raise ApiError("Cổng chỉ nhận c1 / c2 / c3 / a")
        if not isinstance(on, bool):
            raise ApiError("on phải là true hoặc false")
        meta = PORT_META[port]

        with self._write_lock:
            phase, detail, sess = self._phase_of(dev_id)
            if sess is None or phase != "ready" or sess.loop is None:
                raise ApiError(f"Thiết bị chưa sẵn sàng ({phase}{(': ' + detail) if detail else ''})", 409)
            cur = sess.props.get(16)
            if not isinstance(cur, int):
                raise ApiError("Chưa đọc được cổng, thử lại sau", 409)
            bit = 1 << meta["bit"]
            target = (cur | bit) if on else (cur & ~bit)
            if target == cur:
                return self.snapshot(dev_id)

            async def _do(s):
                return await s.set_prop(16, target)

            try:
                fut = asyncio.run_coroutine_threadsafe(_do(sess), sess.loop)
                resp = fut.result(timeout=25.0)
            except concurrent.futures.TimeoutError:
                raise ApiError("Thiết bị không phản hồi kịp", 504) from None
            except Exception as exc:  # noqa: BLE001
                raise ApiError(f"Ghi thất bại:{exc}", 502) from None
            if resp is None:
                raise ApiError("Thiết bị không phản hồi", 502)
        return self.snapshot(dev_id)

    def set_countdown(self, dev_id: str, port: str, minutes: Any) -> dict:
        port = str(port or "").lower()
        if port not in PORT_META:
            raise ApiError("Cổng chỉ nhận c1 / c2 / c3 / a")
        piid = PORT_META[port]["timer_piid"]
        piid_i, minutes_i = self._validate_piid(piid, minutes)
        if isinstance(minutes, bool):
            raise ApiError("minutes phải là số nguyên 0~1440")

        async def _do(sess):
            return await sess.set_prop(piid_i, minutes_i)

        return self._run_write(dev_id, _do)

    def set_mode(self, dev_id: str, mode: Any) -> dict:
        if isinstance(mode, str) and not mode.strip().lstrip("-").isdigit():
            key = mode.strip().lower()
            if key not in SCENE_ALIASES:
                raise ApiError(f"Chế độ sạc không rõ:{mode}(dùng được: ai / digital / single / balance hoặc 1~4)")
            val = SCENE_ALIASES[key]
        else:
            val = self._validate_piid(5, mode)[1]

        async def _do(sess):
            return await sess.set_prop(5, val)

        return self._run_write(dev_id, _do)

    def set_settings(self, dev_id: str, updates: dict) -> dict:
        if not isinstance(updates, dict) or not updates:
            raise ApiError("Không có mục cần sửa")
        planned: list[tuple[int, int]] = []
        unknown = [k for k in updates if k not in SETTING_KEYS]
        if unknown:
            raise ApiError(f"Mục cài đặt không rõ:{', '.join(unknown)}(sửa được:{', '.join(SETTING_KEYS)})")
        for key, value in updates.items():
            if key == "scene" and isinstance(value, str) and not value.strip().lstrip("-").isdigit():
                k = value.strip().lower()
                if k not in SCENE_ALIASES:
                    raise ApiError(f"Chế độ sạc không rõ:{value}")
                value = SCENE_ALIASES[k]
            piid, val = self._validate_piid(SETTING_KEYS[key], value)
            planned.append((piid, val))
        last: Optional[dict] = None
        for piid, val in planned:
            async def _do(sess, p=piid, v=val):
                return await sess.set_prop(p, v)
            last = self._run_write(dev_id, _do)
        return last if last is not None else self.snapshot(dev_id)

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    def _on_login_ready(self, cfg: dict) -> str:
        if self.demo:
            raise ApiError("Demo không thêm được thiết bị thật")
        return self.add_device(cfg, connect=True)

    def login_start(self, mode: str = "qr") -> dict:
        if self.demo:
            raise ApiError("Demo không hỗ trợ quét QR", 400)
        return self._login.start("browser" if str(mode).lower() in ("browser", "web") else "qr")

    def login_status(self) -> dict:
        return self._login.status()

    def login_pick(self, did: str) -> dict:
        if not did:
            raise ApiError("Thiếu did")
        return self._login.pick(str(did))

    def login_cancel(self) -> dict:
        return self._login.cancel()

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    def update_ui(self, updates: dict) -> dict:
        if not isinstance(updates, dict):
            raise ApiError("ui phải là đối tượng")
        with self._lock:
            for k, v in updates.items():
                if k not in DEFAULT_UI:
                    raise ApiError(f"Mục giao diện không rõ:{k}")
                if k == "auto_start" and self.demo:
                    raise ApiError("Demo không đổi được tự khởi động", 400)
                if k == "ball_pos":
                    self.ui[k] = normalize_ball_pos(v)
                elif k in UI_ENUMS:
                    allowed = UI_ENUMS[k]
                    if not isinstance(v, str) or v not in allowed:
                        raise ApiError(f"{k} chỉ nhận {' / '.join(allowed)}")
                    self.ui[k] = v
                else:
                    if not isinstance(v, bool):
                        raise ApiError(f"{k} phải là true hoặc false")
                    self.ui[k] = v
            self._save()
            result = dict(self.ui)

        cb = getattr(self, "on_ui_changed", None)
        if callable(cb):
            try:
                cb(result)
            except Exception as exc:  # noqa: BLE001
                log.warning("Lỗi khi áp dụng cài đặt giao diện: %s", exc)
        return result


def _safe_radio_reset() -> None:
    try:
        radio_toggle_sync()
    except Exception as exc:  # noqa: BLE001
        log.warning("Đặt lại Bluetooth thất bại: %s", exc)
