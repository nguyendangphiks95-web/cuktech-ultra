
from __future__ import annotations

import logging
import threading
import time
import webbrowser
from typing import Callable, Optional

from .xcloud import QrCodeXiaomiCloudClient, XiaomiCloudLoginError

_LOGGER = logging.getLogger("cuktech.login")


DEVICE_HINTS = ("njcuk", "ad1204", "cuktech", "charger", "10u", "10号", "10 号", "酷态科")

POLL_TICK = 0.5
BEACONKEY_TIMEOUT = 20.0


def _mask(secret: str, keep: int = 4) -> str:
    if not secret:
        return "<trống>"
    return f"len={len(secret)} …{secret[-keep:]}"


def _is_relevant(dev) -> bool:
    blob = f"{getattr(dev, 'model', '')} {getattr(dev, 'name', '')}".lower()
    return any(h in blob for h in DEVICE_HINTS)


class LoginManager:


    def __init__(self, on_ready: Optional[Callable[[dict], Optional[str]]] = None,
                 on_event: Optional[Callable[[str, str], None]] = None):
        self._on_ready = on_ready
        self._on_event = on_event
        self._lock = threading.Lock()
        self._client: Optional[QrCodeXiaomiCloudClient] = None
        self._thread: Optional[threading.Thread] = None
        self._cancel = threading.Event()
        self._state = "idle"
        self._message = ""
        self._qr: Optional[str] = None
        self._login_url: Optional[str] = None
        self._devices: list[dict] = []
        self._config: Optional[dict] = None
        self._added_id: Optional[str] = None
        self._started_at = 0.0
        self._expires_in = 300
        self._mode = "qr"


    def start(self, mode: str = "qr") -> dict:

        self.cancel()
        self._cancel.clear()
        self._mode = mode
        self._config = None
        self._added_id = None
        self._devices = []
        self._qr = None
        self._login_url = None
        self._set("waiting", "Đang lấy mã QR…")

        try:
            client = QrCodeXiaomiCloudClient()
            info = client.start_qr_login()
        except Exception as e:
            _LOGGER.exception("Không lấy được mã QR")
            self._set("error", f"Lấy mã QR thất bại:{e}")
            return self.status()

        self._client = client
        self._qr = info.get("qr_image")
        self._login_url = info.get("login_url")
        self._started_at = time.time()
        self._expires_in = int(getattr(client, "_timeout", 300) or 300)

        if mode == "browser" and self._login_url:
            try:
                webbrowser.open(self._login_url)
                self._set("waiting", "Đăng nhập trên trình duyệt để tiếp tục")
            except Exception as e:  # noqa: BLE001
                _LOGGER.warning("Mở trình duyệt thất bại: %s", e)
                self._set("waiting", "Hãy chép liên kết vào trình duyệt")
        else:
            self._set("waiting", "Quét mã QR bằng Mi Home")

        self._thread = threading.Thread(target=self._wait_and_finish, args=(client,), daemon=True)
        self._thread.start()
        return self.status()

    def status(self) -> dict:
        with self._lock:
            remain = max(0, int(self._expires_in - (time.time() - self._started_at))) \
                if self._state == "waiting" else 0
            return {
                "state": self._state,
                "message": self._message,
                "qr": self._qr,
                "login_url": self._login_url,
                "mode": self._mode,
                "remain": remain,
                "devices": list(self._devices),
                "config": dict(self._config) if self._config else None,
                "added_id": self._added_id,
            }

    def pick(self, did: str) -> dict:

        if self._state != "need_pick":
            return self.status()
        dev = next((d for d in self._devices if d.get("did") == did), None)
        if dev is None:
            return self.status()
        client = self._client
        self._set("fetching", f"Đang lấy khoá Bluetooth của «{dev.get('name') or 'Thiết bị'}»…")
        self._thread = threading.Thread(target=self._finish_with, args=(client, dev), daemon=True)
        self._thread.start()
        return self.status()

    def cancel(self) -> dict:
        self._cancel.set()
        client = self._client
        if client is not None:
            try:
                client.stop_poll()
            except Exception:  # noqa: BLE001
                pass
        th = self._thread
        if th and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=1.0)
        self._thread = None
        if self._state not in ("ready", "idle"):
            self._set("cancelled", "Đã huỷ")
        return self.status()


    def _wait_and_finish(self, client: QrCodeXiaomiCloudClient) -> None:
        deadline = time.time() + self._expires_in + 30
        while time.time() < deadline:
            if self._cancel.is_set():
                return
            if client._poll_done:          # noqa: SLF001
                break
            self._heartbeat()
            time.sleep(POLL_TICK)
        else:
            self._set("error", "Mã QR hết hạn, hãy làm mới")
            return

        if client._poll_error:             # noqa: SLF001
            self._set("error", str(client._poll_error))
            return

        self._set("fetching", "Đã đăng nhập, đang tải thiết bị…")
        try:
            client.complete_qr_login()
            _LOGGER.info("serviceToken: %s", _mask(client._service_token or ""))
            devices = client.get_devices()
        except XiaomiCloudLoginError as e:
            self._set("error", str(e))
            return
        except Exception as e:             # noqa: BLE001
            _LOGGER.exception("Tải thiết bị lỗi")
            self._set("error", f"Tải danh sách thiết bị thất bại:{e}")
            return

        if not devices:
            self._set("error", "Không có thiết bị; hãy thêm củ sạc vào Mi Home trước")
            return


        relevant = [d for d in devices if _is_relevant(d)]
        candidates = relevant or devices
        candidates = self._rank(candidates)
        if len(candidates) == 1:
            d = candidates[0]
            self._finish_with(client, {"did": d.did, "name": d.name, "model": d.model,
                                       "mac": d.mac, "_token": d.token})
            return

        self._devices = [{"did": d.did, "name": d.name, "model": d.model, "mac": d.mac}
                         for d in candidates]
        self._set("need_pick", f"Tài khoản có {len(candidates)} thiết bị, hãy chọn thiết bị cần thêm")

    def _finish_with(self, client: QrCodeXiaomiCloudClient, dev: dict) -> None:
        token = dev.get("_token")
        if token is None:
            try:
                all_devs = client.get_devices()
            except Exception as e:          # noqa: BLE001
                self._set("error", f"Lấy lại thiết bị thất bại:{e}")
                return
            match = next((d for d in all_devs if d.did == dev.get("did")), None)
            if match is None:
                self._set("error", "Thiết bị không còn trong tài khoản, đăng nhập lại")
                return
            token = match.token
            dev = {"did": match.did, "name": match.name, "model": match.model, "mac": match.mac}

        if self._cancel.is_set():
            return
        try:
            key = client.get_beaconkey(dev["did"], timeout=BEACONKEY_TIMEOUT)
        except Exception as e:              # noqa: BLE001
            _LOGGER.exception("Lấy beaconkey thất bại")
            self._set("error", f"Lấy khoá Bluetooth thất bại:{e}")
            return
        if not key:
            self._set("error", "Không lấy được khoá Bluetooth. Kiểm tra liên kết Mi Home và firmware")
            return

        mac = (dev.get("mac") or "").upper()
        if not mac:
            self._set("error", "Thiết bị không có địa chỉ MAC")
            return
        cfg = {
            "name": dev.get("name") or "CUKTECH 10U",
            "model": dev.get("model") or "",
            "mac": mac,
            "token": token,
            "ble_key": key,
            "did": dev.get("did") or "",
        }
        _LOGGER.info("Đăng nhập xong: %s (%s) mac=%s token=%s ble_key=%s",
                     cfg["name"], cfg["model"], cfg["mac"], _mask(cfg["token"]),
                     _mask(cfg["ble_key"]))
        with self._lock:
            self._config = cfg
        added = None
        if self._on_ready is not None:
            try:
                added = self._on_ready(cfg)
            except Exception as e:          # noqa: BLE001
                _LOGGER.exception("Lưu thiết bị thất bại")
                self._set("error", f"Lưu thiết bị thất bại:{e}")
                return
        else:

            pass
        with self._lock:
            self._added_id = added
        self._set("ready", f"Đã thêm:{cfg['name']}")

    def _heartbeat(self) -> None:
        with self._lock:
            if self._state == "waiting":
                remain = max(0, int(self._expires_in - (time.time() - self._started_at)))
                base = ("Quét mã QR bằng Mi Home" if self._mode == "qr"
                        else "Đăng nhập trên trình duyệt để tiếp tục")
                self._message = f"{base}(còn {remain} giây)"

    def _set(self, state: str, message: str) -> None:
        with self._lock:
            self._state = state
            self._message = message
        _LOGGER.info("Trạng thái đăng nhập: %s - %s", state, message)
        if self._on_event:
            try:
                self._on_event(state, message)
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _rank(devices: list) -> list:
        def score(d) -> int:
            blob = f"{getattr(d, 'model', '')} {getattr(d, 'name', '')}".lower()
            return -sum(1 for h in DEVICE_HINTS if h in blob)
        return sorted(devices, key=score)
