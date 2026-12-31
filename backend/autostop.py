
from __future__ import annotations

import re
import threading
import time
from collections import deque
from typing import Any, Optional

from .guard import GUARD_PORT_META, GUARD_PORTS

MIN_IDLE_CURRENT = 0.05

DEFAULT_AUTOSTOP: dict[str, Any] = {
    "enabled": True,
    "minutes": 10.0,
    "voltage": 15.0,
    "ports": ["c1", "c2", "c3", "a"],
}

AUTOSTOP_LIMITS = {
    "minutes": (0.05, 720.0, 2),
    "voltage": (5.0, 20.0, 1),
}
AUTOSTOP_KEYS = ("enabled", "minutes", "voltage", "ports")
MAX_EVENTS = 20
VIEW_EVENTS = 6


class AutoStopConfigError(ValueError):
    pass


def _to_float(value: Any, key: str) -> float:
    if isinstance(value, bool):
        raise AutoStopConfigError(f"{key} phải là số")
    try:
        f = float(value)
    except (TypeError, ValueError):
        raise AutoStopConfigError(f"{key} phải là số") from None
    if f != f or f in (float("inf"), float("-inf")):
        raise AutoStopConfigError(f"{key} phải là số hữu hạn")
    return f


def _norm_ports(value: Any) -> list[str]:

    if isinstance(value, str):
        raw = [x for x in re.split(r"[,\s, ]+", value.strip().lower()) if x]
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        raise AutoStopConfigError("ports phải là danh sách cổng, ví dụ [c1, c2]")
    out: list[str] = []
    for x in raw:
        s = str(x).strip().lower()
        if s not in GUARD_PORTS:
            raise AutoStopConfigError(f"Cổng chỉ nhận c1 / c2 / c3 / a (nhận được {x!r})")
        if s not in out:
            out.append(s)
    return out


def apply_updates(current: dict, updates: Any) -> dict:

    if not isinstance(updates, dict) or not updates:
        raise AutoStopConfigError("Nội dung yêu cầu phải là đối tượng JSON không rỗng")
    unknown = [k for k in updates if k not in AUTOSTOP_KEYS]
    if unknown:
        raise AutoStopConfigError(
            f"Trường không rõ:{', '.join(map(str, unknown))}(sửa được:{', '.join(AUTOSTOP_KEYS)})"
        )
    cur_ports = current.get("ports")
    if not isinstance(cur_ports, (list, tuple)):
        cur_ports = DEFAULT_AUTOSTOP["ports"]
    out = {
        "enabled": bool(current.get("enabled", DEFAULT_AUTOSTOP["enabled"])),
        "minutes": float(current.get("minutes", DEFAULT_AUTOSTOP["minutes"])),
        "voltage": float(current.get("voltage", DEFAULT_AUTOSTOP["voltage"])),
        "ports": list(cur_ports),
    }
    if "enabled" in updates:
        if not isinstance(updates["enabled"], bool):
            raise AutoStopConfigError("enabled phải là true hoặc false")
        out["enabled"] = updates["enabled"]
    if "ports" in updates:
        out["ports"] = _norm_ports(updates["ports"])
    for key, (lo, hi, nd) in AUTOSTOP_LIMITS.items():
        if key in updates:
            f = _to_float(updates[key], key)
            if not (lo <= f <= hi):
                raise AutoStopConfigError(f"{key} ngoài phạm vi {lo}~{hi}(nhận được {updates[key]})")
            out[key] = round(f, nd)
    return out


def normalize_autostop(raw: Any) -> dict[str, Any]:

    out = {
        "enabled": bool(DEFAULT_AUTOSTOP["enabled"]),
        "minutes": float(DEFAULT_AUTOSTOP["minutes"]),
        "voltage": float(DEFAULT_AUTOSTOP["voltage"]),
        "ports": list(DEFAULT_AUTOSTOP["ports"]),
    }
    if not isinstance(raw, dict):
        return out
    for key in AUTOSTOP_KEYS:
        if key in raw:
            try:
                out = apply_updates(out, {key: raw[key]})
            except AutoStopConfigError:
                pass
    return out


def rule_matches(voltage: float, current: float, cfg: dict) -> bool:

    if voltage < cfg["voltage"] - 1e-9:
        return False
    return current <= MIN_IDLE_CURRENT + 1e-9


class _DevState:
    __slots__ = ("pending", "events", "seq", "trips", "tripping")

    def __init__(self) -> None:
        self.pending: dict[str, float] = {}
        self.events: deque[dict] = deque(maxlen=MAX_EVENTS)
        self.seq = 0
        self.trips = 0
        self.tripping: set[str] = set()


class AutoStopMonitor:


    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._states: dict[str, _DevState] = {}

    def _state(self, dev_id: str) -> _DevState:
        st = self._states.get(dev_id)
        if st is None:
            st = _DevState()
            self._states[dev_id] = st
        return st

    def tick(self, dev_id: str, cfg: dict, phase: Optional[str],
             mask: Optional[int], ports: dict, now: Optional[float] = None) -> list[dict]:

        now = time.monotonic() if now is None else now
        with self._lock:
            st = self._state(dev_id)
            if not cfg.get("enabled") or phase != "ready" or not isinstance(mask, int):
                st.pending.clear()
                return []
            trips: list[dict] = []
            watch = list(cfg.get("ports") or [])
            for port in list(st.pending):
                if port not in watch:
                    st.pending.pop(port, None)
            hold_sec = float(cfg["minutes"]) * 60.0
            for port in watch:
                meta = GUARD_PORT_META[port]
                if not ((mask >> meta["bit"]) & 1):
                    st.pending.pop(port, None)
                    continue
                d = ports.get(meta["piid"])
                if not isinstance(d, dict):
                    st.pending.pop(port, None)
                    continue
                v = float(d.get("voltage") or 0.0)
                a = float(d.get("current") or 0.0)
                if not rule_matches(v, a, cfg):
                    st.pending.pop(port, None)
                    continue
                t0 = st.pending.setdefault(port, now)
                elapsed = now - t0
                if elapsed >= hold_sec - 1e-9 and port not in st.tripping:
                    st.tripping.add(port)
                    st.pending.pop(port, None)
                    trips.append({
                        "port": port, "voltage": round(v, 1), "current": round(a, 1),
                        "elapsed": round(elapsed, 1),
                    })
            return trips

    def finish_trip(self, dev_id: str, port: str, ok: bool, error: str,
                    voltage: float, current: float, elapsed: float) -> dict:

        with self._lock:
            st = self._state(dev_id)
            st.tripping.discard(port)
            st.seq += 1
            if ok:
                st.trips += 1
            ev = {
                "seq": st.seq,
                "ts": round(time.time(), 3),
                "port": port,
                "voltage": round(float(voltage), 1),
                "current": round(float(current), 1),
                "elapsed": round(float(elapsed), 1),
                "ok": bool(ok),
                "error": str(error or ""),
            }
            st.events.append(ev)
            return dict(ev)

    def drop_pending(self, dev_id: str) -> None:

        with self._lock:
            st = self._states.get(dev_id)
            if st is not None:
                st.pending.clear()

    def forget(self, dev_id: str) -> None:
        with self._lock:
            self._states.pop(dev_id, None)

    def view(self, dev_id: str, cfg: dict, phase: Optional[str],
             now: Optional[float] = None) -> dict:
        now = time.monotonic() if now is None else now
        with self._lock:
            st = self._states.get(dev_id)
            active = bool(cfg.get("enabled")) and phase == "ready"
            watch = list(cfg.get("ports") or [])
            pending: dict[str, float] = {}
            if st is not None and active:
                for port, t0 in st.pending.items():
                    if port in watch:
                        pending[port] = round(max(0.0, now - t0), 1)
            events = list(reversed(st.events))[:VIEW_EVENTS] if st is not None else []
            return {
                "active": active,
                "pending": pending,
                "trips": st.trips if st is not None else 0,
                "seq": st.seq if st is not None else 0,
                "events": [dict(e) for e in events],
            }
