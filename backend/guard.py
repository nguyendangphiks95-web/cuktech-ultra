
from __future__ import annotations

import csv
import json
import logging
import os
import re
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("cuktech.guard")


GUARD_PORTS = ("c1", "c2", "c3", "a")
GUARD_PORT_META = {
    "c1": {"piid": 1, "bit": 0},
    "c2": {"piid": 2, "bit": 1},
    "c3": {"piid": 3, "bit": 2},
    "a": {"piid": 4, "bit": 3},
}

MIN_TRIP_CURRENT = 0.05

DEFAULT_GUARD: dict[str, Any] = {
    "enabled": True,
    "strict": False,
    "ports": ["c1", "c2"],
    "voltage": 15.0,
    "current": 0.2,
    "hold": 1.0,
}


GUARD_LIMITS = {
    "voltage": (5.0, 20.0, 1),
    "current": (0.05, 5.0, 2),
    "hold": (0.5, 30.0, 1),
}
GUARD_KEYS = ("enabled", "strict", "ports", "voltage", "current", "hold")
MAX_EVENTS = 20
VIEW_EVENTS = 6
MAX_LOG_ROWS = 5000


def _iso_local(ts: float) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).astimezone().isoformat(timespec="seconds")
    except Exception:  # noqa: BLE001
        return ""


_CSV_FORMULA_PREFIX = ("=", "+", "-", "@")


def csv_safe(value: Any) -> str:

    s = str(value if value is not None else "")
    if not s:
        return s
    stripped = s.lstrip()
    if s[0] in ("\t", "\r", "\n") or (stripped and stripped[0] in _CSV_FORMULA_PREFIX):
        return "'" + s
    return s


class GuardConfigError(ValueError):
    pass


def _to_float(value: Any, key: str) -> float:
    if isinstance(value, bool):
        raise GuardConfigError(f"{key} phải là số")
    try:
        f = float(value)
    except (TypeError, ValueError):
        raise GuardConfigError(f"{key} phải là số") from None
    if f != f or f in (float("inf"), float("-inf")):
        raise GuardConfigError(f"{key} phải là số hữu hạn")
    return f


def _norm_ports(value: Any) -> list[str]:
    if isinstance(value, str):
        raw = [x for x in re.split(r"[,\s, ]+", value.strip().lower()) if x]
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        raise GuardConfigError("ports phải là danh sách cổng, ví dụ [c1, c2]")
    out: list[str] = []
    for x in raw:
        s = str(x).strip().lower()
        if s not in GUARD_PORTS:
            raise GuardConfigError(f"Cổng chỉ nhận c1 / c2 / c3 / a (nhận được {x!r})")
        if s not in out:
            out.append(s)
    return out


def apply_updates(current: dict, updates: Any) -> dict:

    if not isinstance(updates, dict) or not updates:
        raise GuardConfigError("Nội dung yêu cầu phải là đối tượng JSON không rỗng")
    unknown = [k for k in updates if k not in GUARD_KEYS]
    if unknown:
        raise GuardConfigError(f"Trường không rõ:{', '.join(map(str, unknown))}(sửa được:{', '.join(GUARD_KEYS)})")
    out = {
        "enabled": bool(current.get("enabled", DEFAULT_GUARD["enabled"])),
        "strict": bool(current.get("strict", DEFAULT_GUARD["strict"])),
        "ports": list(current.get("ports") or []),
        "voltage": float(current.get("voltage", DEFAULT_GUARD["voltage"])),
        "current": float(current.get("current", DEFAULT_GUARD["current"])),
        "hold": float(current.get("hold", DEFAULT_GUARD["hold"])),
    }
    for flag in ("enabled", "strict"):
        if flag in updates:
            if not isinstance(updates[flag], bool):
                raise GuardConfigError(f"{flag} phải là true hoặc false")
            out[flag] = updates[flag]
    if "ports" in updates:
        out["ports"] = _norm_ports(updates["ports"])
    for key, (lo, hi, nd) in GUARD_LIMITS.items():
        if key in updates:
            f = _to_float(updates[key], key)
            if not (lo <= f <= hi):
                raise GuardConfigError(f"{key} ngoài phạm vi {lo}~{hi}(nhận được {updates[key]})")
            out[key] = round(f, nd)
    return out


def normalize_guard(raw: Any) -> dict[str, Any]:

    out = {
        "enabled": bool(DEFAULT_GUARD["enabled"]),
        "strict": bool(DEFAULT_GUARD["strict"]),
        "ports": list(DEFAULT_GUARD["ports"]),
        "voltage": float(DEFAULT_GUARD["voltage"]),
        "current": float(DEFAULT_GUARD["current"]),
        "hold": float(DEFAULT_GUARD["hold"]),
    }
    if not isinstance(raw, dict):
        return out
    for key in GUARD_KEYS:
        if key in raw:
            try:
                out = apply_updates(out, {key: raw[key]})
            except GuardConfigError:
                pass
    return out


def rule_matches(voltage: float, current: float, cfg: dict) -> bool:

    if voltage < cfg["voltage"] - 1e-9:
        return False
    if cfg.get("strict"):
        return True
    return MIN_TRIP_CURRENT < current <= cfg["current"] + 1e-9


class _DevState:
    __slots__ = ("pending", "events", "seq", "trips", "tripping")

    def __init__(self) -> None:
        self.pending: dict[str, float] = {}
        self.events: deque[dict] = deque(maxlen=MAX_EVENTS)
        self.seq = 0
        self.trips = 0
        self.tripping: set[str] = set()


class GuardLog:


    COLUMNS = ("ts", "time", "device_id", "device", "port", "voltage", "current",
               "elapsed", "ok", "error", "seq", "firmware", "snapshot")

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}
        self._rows = 0
        self._loaded = False


    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        counts: dict[str, int] = {}
        rows = 0
        try:
            if self.path.exists() and self.path.stat().st_size > 0:
                with self.path.open("r", encoding="utf-8-sig", newline="") as f:
                    reader = csv.DictReader(f)
                    for r in reader:
                        rows += 1
                        did = str(r.get("device_id") or "")
                        if did:
                            counts[did] = counts.get(did, 0) + 1
        except Exception as exc:  # noqa: BLE001
            log.warning("Đọc lịch sử bảo vệ %s thất bại: %s", self.path.name, exc)
        self._counts = counts
        self._rows = rows

    def _trim_locked(self) -> None:

        try:
            with self.path.open("r", encoding="utf-8-sig", newline="") as f:
                reader = csv.reader(f)
                try:
                    header = next(reader)
                except StopIteration:
                    return
                rows = [r for r in reader if r]
            if len(rows) <= MAX_LOG_ROWS:
                self._rows = len(rows)
                return
            rows = rows[-MAX_LOG_ROWS:]
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            with tmp.open("w", encoding="utf-8", newline="") as f:
                f.write("\ufeff")
                w = csv.writer(f, lineterminator="\r\n")
                w.writerow(header)
                w.writerows(rows)
            os.replace(tmp, self.path)
            self._rows = len(rows)

            try:
                did_idx = header.index("device_id")
            except ValueError:
                did_idx = 2
            counts: dict[str, int] = {}
            for r in rows:
                if len(r) > did_idx and r[did_idx]:
                    did = r[did_idx]
                    counts[did] = counts.get(did, 0) + 1
            self._counts = counts
        except Exception as exc:  # noqa: BLE001
            log.warning("Cắt bớt lịch sử bảo vệ thất bại: %s", exc)


    def count(self, dev_id: str) -> int:
        with self._lock:
            self._ensure_loaded()
            return int(self._counts.get(dev_id, 0))

    def append(self, event: dict, *, device_id: str, device: str = "",
               firmware: str = "", snapshot: Optional[dict] = None) -> None:
        ts = float(event.get("ts") or time.time())
        snap_txt = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")) if snapshot else ""
        row = [
            f"{ts:.3f}", _iso_local(ts), csv_safe(device_id), csv_safe(device),
            csv_safe(str(event.get("port") or "").lower()),
            f"{float(event.get('voltage') or 0):.1f}",
            f"{float(event.get('current') or 0):.1f}", f"{float(event.get('elapsed') or 0):.1f}",
            "1" if event.get("ok") else "0", csv_safe(event.get("error")),
            str(int(event.get("seq") or 0)), csv_safe(firmware), snap_txt,
        ]
        with self._lock:
            self._ensure_loaded()
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                new_file = not self.path.exists() or self.path.stat().st_size == 0
                with self.path.open("a", encoding="utf-8", newline="") as f:
                    if new_file:
                        f.write("\ufeff")
                        csv.writer(f, lineterminator="\r\n").writerow(self.COLUMNS)
                    csv.writer(f, lineterminator="\r\n").writerow(row)
                self._rows += 1
                if device_id:
                    self._counts[device_id] = int(self._counts.get(device_id, 0)) + 1
                if self._rows > MAX_LOG_ROWS:
                    self._trim_locked()
            except Exception as exc:  # noqa: BLE001
                log.warning("Ghi lịch sử bảo vệ %s thất bại: %s", self.path.name, exc)

    def read_all(self) -> list[dict]:

        with self._lock:
            if not self.path.exists():
                return []
            out: list[dict] = []
            try:
                with self.path.open("r", encoding="utf-8-sig", newline="") as f:
                    for r in csv.DictReader(f):
                        try:
                            row: dict[str, Any] = {
                                "ts": float(r.get("ts") or 0),
                                "device_id": str(r.get("device_id") or ""),
                                "device": str(r.get("device") or ""),
                                "port": str(r.get("port") or "").lower(),
                                "voltage": round(float(r.get("voltage") or 0), 1),
                                "current": round(float(r.get("current") or 0), 1),
                                "elapsed": round(float(r.get("elapsed") or 0), 1),
                                "ok": str(r.get("ok") or "").strip().lower() in ("1", "true", "yes"),
                                "error": str(r.get("error") or ""),
                                "seq": int(float(r.get("seq") or 0)),
                                "firmware": str(r.get("firmware") or ""),
                            }
                            raw_snap = r.get("snapshot") or ""
                            if raw_snap:
                                try:
                                    row["snapshot"] = json.loads(raw_snap)
                                except Exception:  # noqa: BLE001
                                    pass
                            out.append(row)
                        except (TypeError, ValueError):
                            continue
            except Exception as exc:  # noqa: BLE001
                log.warning("Đọc lịch sử bảo vệ %s thất bại: %s", self.path.name, exc)
            return out

    def recent(self, device_id: str, limit: Optional[int] = None) -> list[dict]:

        rows = [r for r in self.read_all() if r.get("device_id") == device_id]
        rows.sort(key=lambda r: (float(r.get("ts") or 0), int(r.get("seq") or 0)))
        if limit is not None and limit > 0:
            rows = rows[-limit:]
        out: list[dict] = []
        for r in reversed(rows):
            ev: dict[str, Any] = {k: r[k] for k in ("seq", "ts", "port", "voltage", "current",
                                                     "elapsed", "ok", "error") if k in r}
            if "snapshot" in r:
                ev["snapshot"] = r["snapshot"]
            out.append(ev)
        return out


class GuardMonitor:


    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._states: dict[str, _DevState] = {}

    def _state(self, dev_id: str) -> _DevState:
        st = self._states.get(dev_id)
        if st is None:
            st = _DevState()
            self._states[dev_id] = st
        return st

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    def tick(self, dev_id: str, cfg: dict, phase: Optional[str],
             mask: Optional[int], ports: dict, now: Optional[float] = None) -> list[dict]:

        now = time.monotonic() if now is None else now
        with self._lock:
            st = self._state(dev_id)
            if not cfg.get("enabled") or phase != "ready" or not isinstance(mask, int):
                st.pending.clear()
                return []
            watch = list(cfg.get("ports") or [])
            for port in list(st.pending):
                if port not in watch:
                    st.pending.pop(port, None)
            trips: list[dict] = []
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
                if elapsed >= float(cfg["hold"]) - 1e-9 and port not in st.tripping:
                    st.tripping.add(port)
                    st.pending.pop(port, None)
                    trips.append({
                        "port": port, "voltage": round(v, 1), "current": round(a, 1),
                        "elapsed": round(elapsed, 1),
                    })
            return trips

    def finish_trip(self, dev_id: str, port: str, ok: bool, error: str,
                    voltage: float, current: float, elapsed: float,
                    snapshot: Optional[dict] = None) -> dict:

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
            if snapshot:
                ev["snapshot"] = snapshot
            st.events.append(ev)
            return dict(ev)

    def restore(self, dev_id: str, events: list[dict], trips: Optional[int] = None,
                seq: Optional[int] = None) -> None:

        with self._lock:
            st = self._state(dev_id)
            ordered = sorted((dict(e) for e in events if isinstance(e, dict)),
                             key=lambda e: (int(e.get("seq") or 0), float(e.get("ts") or 0)))
            recent = ordered[-MAX_EVENTS:]
            st.events = deque(recent, maxlen=MAX_EVENTS)
            st.trips = int(trips if trips is not None else sum(1 for e in recent if e.get("ok")))
            st.seq = max([int(seq or 0)] + [int(e.get("seq") or 0) for e in recent])

    def drop_pending(self, dev_id: str) -> None:

        with self._lock:
            st = self._states.get(dev_id)
            if st is not None:
                st.pending.clear()

    def forget(self, dev_id: str) -> None:
        with self._lock:
            self._states.pop(dev_id, None)

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    def view(self, dev_id: str, cfg: dict, phase: Optional[str],
             now: Optional[float] = None) -> dict:
        now = time.monotonic() if now is None else now
        with self._lock:
            st = self._states.get(dev_id)
            active = bool(cfg.get("enabled")) and phase == "ready"
            pending: dict[str, float] = {}
            if st is not None and active:
                for port, t0 in st.pending.items():
                    if port in (cfg.get("ports") or []):
                        pending[port] = round(max(0.0, now - t0), 1)
            events = list(reversed(st.events))[:VIEW_EVENTS] if st is not None else []
            return {
                "active": active,
                "pending": pending,
                "trips": st.trips if st is not None else 0,
                "seq": st.seq if st is not None else 0,
                "events": [dict(e) for e in events],
            }
