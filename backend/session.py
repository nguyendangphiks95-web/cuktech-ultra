
from __future__ import annotations

import asyncio
import logging
import queue
import time
from typing import Any, Optional

from .ble import CuktechBLEController, protocol
from . import state as app_state

log = logging.getLogger("cuktech.session")

SIID = protocol.SIID_CHARGER


SETTING_PIIDS = (5, 6, 7, 8, 9, 10, 11, 12, 13, 15, 16, 19, 20, 21)
CAP_PIIDS = (17, 18)
PORT_PIIDS = (1, 2, 3, 4)
PORT_NAMES = {1: "c1", 2: "c2", 3: "c3", 4: "a"}

RECONNECT_DELAYS = (2.0, 5.0, 10.0, 15.0, 30.0)


RADIO_RESET_EVERY = 0
PORT_REFRESH_SEC = 10.0


class DeviceSession:


    def __init__(self, config: dict, events: Optional["queue.Queue[tuple]"] = None):
        self.config = config
        self.events = events
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.ctrl: Optional[CuktechBLEController] = None


        self.props: dict[int, Any] = {}      # piid -> value
        self.ports: dict[int, dict] = {}
        self.device_info: dict[str, str] = {}
        self.phase = "idle"                  # idle/connecting/authenticating/ready/reconnecting/stopped/paused
        self.phase_detail = ""

        self._stop = asyncio.Event()
        self._started = False
        self._force_reconnect = False

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    def start(self) -> None:

        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self._started = True
        try:
            self.loop.run_until_complete(self.run())
        finally:
            try:
                self.loop.close()
            except Exception:  # noqa: BLE001
                pass

    def request_stop(self) -> None:

        if self.loop is not None and self._started:
            try:
                self.loop.call_soon_threadsafe(self._stop.set)
            except RuntimeError:
                pass

    def request_reconnect(self) -> None:

        self._force_reconnect = True

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    def _emit(self, kind: str, *payload: Any) -> None:
        if self.events is not None:
            try:
                self.events.put_nowait((kind, *payload))
            except queue.Full:
                pass
        if kind == "log":
            log.info("%s", payload[0] if payload else "")

    def _set_phase(self, phase: str, detail: str = "") -> None:
        self.phase = phase
        self.phase_detail = detail
        self._emit("phase", phase, detail)

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    def has_credentials(self) -> bool:
        return bool(self.config.get("mac") and self.config.get("token"))

    async def _idle_until_configured(self) -> None:
        while not self._stop.is_set() and not self.has_credentials():
            self._set_phase("login", "Hãy đăng nhập Mi Home trước")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass

    async def run(self) -> None:
        fail_count = 0
        auth_fail_streak = 0
        self._set_phase("connecting" if self.has_credentials() else "login")
        while not self._stop.is_set():
            if not self.has_credentials():
                await self._idle_until_configured()
                if self._stop.is_set():
                    break
            try:
                await self._connect_and_auth()
                fail_count = 0
                auth_fail_streak = 0
                await self._ready_loop()
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                if self._stop.is_set():
                    break
                if str(exc) == "Xác thực thất bại":
                    auth_fail_streak += 1
                else:
                    auth_fail_streak = 0
                if auth_fail_streak >= 3:

                    self._set_phase("auth_failed", "Xác thực lỗi: xoá rồi thêm lại thiết bị")
                    await self._teardown()
                    await self._stop.wait()
                    return
                fail_count += 1
                delay = RECONNECT_DELAYS[min(fail_count - 1, len(RECONNECT_DELAYS) - 1)]
                log.warning("Lỗi phiên (lần %d): %s → kết nối lại sau %.0f giây",
                            fail_count, exc, delay)
                detail = f"{exc}; {delay:.0f}s nữa kết nối lại"
                if fail_count >= 2:
                    detail += "(nếu lỗi nhiều lần, bấm Đặt lại Bluetooth trong Cài đặt)"
                self._set_phase("reconnecting", detail)
                await self._teardown()
                if RADIO_RESET_EVERY and fail_count % RADIO_RESET_EVERY == 0:
                    await self._maybe_radio_reset()
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
        self._set_phase("stopped")
        await self._teardown()

    async def _connect_and_auth(self) -> None:
        self._set_phase("connecting", self.config.get("mac", ""))

        self.ctrl = CuktechBLEController(self.config["mac"],
                                         bytes.fromhex(self.config["token"]))
        await self.ctrl.connect()
        if self._stop.is_set():
            raise asyncio.CancelledError()
        self._set_phase("authenticating")
        ok = await self.ctrl.authenticate()
        if not ok:
            raise ConnectionError("Xác thực thất bại")
        if self._stop.is_set():
            raise asyncio.CancelledError()
        self._emit("log", "Xác thực xong, kênh lệnh sẵn sàng")

        try:
            await self.ctrl.read_device_info()
        except Exception as exc:  # noqa: BLE001
            log.warning("read_device_info lỗi: %s", exc)
        self.device_info = {
            "model": self.config.get("model", ""),
            "name": self.config.get("name", ""),
            "fw": getattr(self.ctrl, "firmware_version", "") or "",
        }
        self._emit("device", dict(self.device_info))
        self._set_phase("ready")

    async def _ready_loop(self) -> None:
        if self._stop.is_set():
            return
        ctrl = self.ctrl
        assert ctrl is not None


        self._emit("log", "Đang đọc toàn bộ thuộc tính…")
        await self.get_properties(SETTING_PIIDS + CAP_PIIDS + PORT_PIIDS)


        last_port_get = 0.0
        while not self._stop.is_set():
            if self._force_reconnect:
                self._force_reconnect = False
                raise ConnectionError("Kết nối lại thủ công")
            now = time.monotonic()
            if now - last_port_get >= PORT_REFRESH_SEC:
                last_port_get = now
                try:
                    await self.refresh_ports()
                except Exception as exc:  # noqa: BLE001
                    raise ConnectionError(f"Làm mới cổng thất bại: {exc}") from exc


            async with ctrl._cmd_lock:
                data = await ctrl.wait_notify("cmd_recv", timeout=0.8)
            if data is None:
                if not ctrl.client.is_connected:
                    raise ConnectionError("Mất kết nối Bluetooth")
                continue
            try:
                pt, _ = await ctrl._try_decode_inline(data)
            except Exception as exc:  # noqa: BLE001
                log.debug("Giải mã dữ liệu đẩy thất bại: %s", exc)
                continue
            if not pt or len(pt) < 8:
                continue
            self._handle_plaintext(pt)

    def _handle_plaintext(self, pt: bytes) -> None:
        piid = pt[7]
        if piid in PORT_PIIDS:
            try:
                hw = None
                val = self.props.get(17 if piid in (1, 2) else 18)

                dec = app_state.decode_port(piid, pt, hw_protocol=hw)
            except Exception as exc:  # noqa: BLE001
                log.debug("decode_port lỗi: %s", exc)
                return
            if dec:
                self.ports[piid] = dec
                self._emit("port", piid, dict(dec))
        elif piid in SETTING_PIIDS or piid in CAP_PIIDS:
            if pt[11] >= 4 and len(pt) >= 17:
                value = int.from_bytes(pt[13:17], "little")
            elif len(pt) >= 14:
                value = pt[13]
            else:
                return
            self.props[piid] = value
            self._emit("prop", piid, value)

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    async def get_properties(self, piids) -> dict[int, Any]:
        ctrl = self.ctrl
        assert ctrl is not None
        out: dict[int, Any] = {}
        for piid in piids:
            if self._stop.is_set():
                break
            try:
                resp = await ctrl.send_miot_command(SIID, piid, value=None)
            except Exception as exc:  # noqa: BLE001
                log.warning("GET PIID%d thất bại: %s", piid, exc)
                raise ConnectionError(f"GET PIID{piid}: {exc}") from exc
            if not resp:
                self._emit("prop", piid, None)
                continue
            value = resp.get("value")
            raw = resp.get("raw")
            if piid in PORT_PIIDS and raw:
                dec = app_state.decode_port(piid, raw)
                if dec:
                    self.ports[piid] = dec
                    out[piid] = dec
                    self._emit("port", piid, dict(dec))
                continue
            if value is not None:
                self.props[piid] = value
                out[piid] = value
                self._emit("prop", piid, value)
        return out

    async def refresh_ports(self) -> None:
        await self.get_properties(PORT_PIIDS)

    async def set_prop(self, piid: int, value: int) -> Optional[dict]:

        ctrl = self.ctrl
        if ctrl is None:
            raise ConnectionError("Phiên chưa sẵn sàng")
        resp = await ctrl.send_miot_command(SIID, piid, value=int(value))
        if resp is None:
            self._emit("log", f"SET PIID{piid}={value} không phản hồi")
            return None
        self._emit("log", f"SET PIID{piid}={value} → "
                          f"{'ack_only' if resp.get('ack_only') else 'ok'}")
        await asyncio.sleep(0.25)
        try:
            back = await ctrl.send_miot_command(SIID, piid, value=None)
        except Exception as exc:  # noqa: BLE001
            log.warning("Đọc lại PIID%d thất bại: %s", piid, exc)
            return resp
        if back and back.get("value") is not None:
            self.props[piid] = back["value"]
            self._emit("prop", piid, back["value"])
        return resp

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    async def _maybe_radio_reset(self) -> None:
        log.warning("Lỗi liên tiếp → thử đặt lại Bluetooth")
        self._emit("log", "Đang đặt lại Bluetooth (tắt→bật)…")
        try:
            await asyncio.to_thread(radio_toggle_sync)
            self._emit("log", "Đặt lại Bluetooth xong")
        except Exception as exc:  # noqa: BLE001
            self._emit("log", f"Đặt lại Bluetooth thất bại: {exc}")

    async def _teardown(self) -> None:
        ctrl = self.ctrl
        self.ctrl = None
        if ctrl is None:
            return
        try:
            await ctrl.stop_all_notifications()
        except Exception:  # noqa: BLE001
            pass
        try:
            await ctrl.disconnect()
        except Exception:  # noqa: BLE001
            pass


# ----------------------------------------------------------------------

# ----------------------------------------------------------------------
def radio_toggle_sync() -> None:

    import asyncio as _asyncio
    from winrt.windows.devices.radios import Radio, RadioState

    async def _inner() -> None:
        access = await Radio.request_access_async()
        if access != 1:
            raise RuntimeError(f"Không có quyền truy cập Bluetooth: {access}")
        radios = await Radio.get_radios_async()
        # RadioKind: Other=0, WiFi=1, MobileBroadband=2, Bluetooth=3, FM=4
        bt = [r for r in radios if r.kind == 3]
        if not bt:
            raise RuntimeError("Không có Bluetooth")
        radio = bt[0]
        await radio.set_state_async(RadioState.OFF)
        await _asyncio.sleep(3.0)
        await radio.set_state_async(RadioState.ON)
        for _ in range(10):
            await _asyncio.sleep(1.0)
            if radio.state == RadioState.ON:
                break

    _asyncio.run(_inner())
