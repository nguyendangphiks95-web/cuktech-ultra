"""CUKTECH BLE Controller - Core BLE connection and command handling."""
import asyncio
import hashlib
import hmac
import logging
import secrets
import struct
import time

try:
    from bleak import BleakClient
except ImportError:
    BleakClient = None

try:
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from cryptography.hazmat.primitives.hmac import HMAC as CryptoHMAC
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.backends import default_backend
    from cryptography.hazmat.primitives.ciphers.aead import AESCCM
except ImportError:
    HKDF = None
    CryptoHMAC = None
    hashes = None
    default_backend = None
    AESCCM = None

from .protocol import (
    DEVICE_MAC, DEVICE_TOKEN,
    HANDLE_DEVICE_INFO, HANDLE_AUTH_CTRL, HANDLE_AUTH_DATA,
    HANDLE_CMD_SEND, HANDLE_CMD_RECV, HANDLE_FW_VERSION,
    CHAR_DEVICE_INFO, CHAR_AUTH_CTRL, CHAR_AUTH_DATA,
    CHAR_CMD_SEND, CHAR_CMD_RECV, CHAR_FW_VERSION,
    SIID_CHARGER, PIID_NAMES, PIID_DISPLAY, PORT_BITS,
    PROTOCOL_NAMES, PD_FIXED_VOLTAGES, PDO_KIND_BY_HIGH_BYTE,
    mac_str_to_bytes, require_runtime_dependencies,
)

_LOGGER = logging.getLogger("cuktech_ble")


class AuthConnectionError(ConnectionError):
    pass


# ============================================================

# ============================================================
class CuktechBLEController:


    def __init__(self, mac=DEVICE_MAC, token=DEVICE_TOKEN):
        require_runtime_dependencies()
        self.mac = mac
        self.token = token
        self.mac_bytes = mac_str_to_bytes(mac)
        self.client = None
        self.authenticated = False
        self._notify_queues = {}
        self._disconnected = False  # set by Bleak disconnect callback on link loss
        self._send_it = 0
        self._dev_it_hi = 0      # device push counter high 16 bits (it rollover tracking)
        self._last_dev_it_lo = 0 # last device push it low 16 bits (rollover detect)
        self.device_model: str = ""
        self.firmware_version: str = ""
        self._miot_seq = 1


        self._cmd_lock = asyncio.Lock()
        self._session_keys = None
        self.init_push_frames = []


        self.on_port_push = None

    async def _forward_push(self, pt):

        if self.on_port_push is None:
            return
        try:
            await self.on_port_push(pt)
        except ConnectionError:
            raise
        except Exception as e:
            _LOGGER.warning("on_port_push failed: %s", e)

    def _make_notify_handler(self, name):

        if name not in self._notify_queues:
            self._notify_queues[name] = asyncio.Queue(maxsize=1024)

        queue = self._notify_queues[name]

        def handler(sender, data):
            try:
                queue.put_nowait(data)
            except asyncio.QueueFull:

                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    queue.put_nowait(data)
                except asyncio.QueueFull:
                    pass
                _LOGGER.warning("Notify queue %s overflow, discarded oldest frame", name)

        return handler

    async def wait_notify(self, name, timeout=5.0):

        queue = self._notify_queues.get(name)
        if not queue:
            return None
        try:
            return await asyncio.wait_for(queue.get(), timeout)
        except asyncio.TimeoutError:
            return None

    def get_pending_notify(self, name):
        """Non-blocking: get one pending notification if available, else None."""
        queue = self._notify_queues.get(name)
        if not queue:
            return None
        try:
            return queue.get_nowait()
        except asyncio.QueueEmpty:
            return None

    def _clear_queue(self, name):

        queue = self._notify_queues.get(name)
        if not queue:
            return
        while True:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def _recv_auth_response(self, channel, label="Dữ liệu"):

        data = await self.wait_notify(channel, timeout=3.0)
        if not data or len(data) < 4:
            return None


        if data[2] == 0x02:

            payload = data[4:]

            await self.client.write_gatt_char(
                CHAR_AUTH_DATA, bytes([0x00, 0x00, 0x03, 0x00]), response=False)
            return payload

        elif data[2] == 0x00 and len(data) >= 6:


            frame_count = min(data[4] + 0x100 * data[5], 100)
            data_id = data[3]
            _LOGGER.debug("Multi-frame auth response: %d frames, ID=0x%02x", frame_count, data_id)


            await self.client.write_gatt_char(
                CHAR_AUTH_DATA, bytes([0x00, 0x00, 0x01, 0x01]), response=False)


            received = b''
            for i in range(frame_count):
                frame = await self.wait_notify(channel, timeout=3.0)
                if not frame:
                    _LOGGER.warning("Frame %d/%d timeout during auth", i+1, frame_count)
                    break

                frm = frame[0] + 0x100 * frame[1]
                received += frame[2:]


            await self.client.write_gatt_char(
                CHAR_AUTH_DATA, bytes([0x00, 0x00, 0x01, 0x00]), response=False)
            return received

        else:
            _LOGGER.warning("Unknown auth response format: data[2]=0x%02x, len=%d, data=%s",
                           data[2], len(data), data.hex())
            return None

    async def _find_device(self, timeout=12.0):

        try:
            from bleak import BleakScanner
        except ImportError:  # pragma: no cover
            return None
        try:
            dev = await BleakScanner.find_device_by_address(self.mac, timeout=timeout)
            if dev is not None:
                _LOGGER.info("Đã tìm thấy thiết bị %s (rssi do hệ thống cấp)", self.mac)
            return dev
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Quét thiết bị thất bại: %s", exc)
            return None

    def _has_miot_service(self) -> bool:

        try:
            services = self.client.services
        except Exception:  # noqa: BLE001
            return True
        if services is None:
            return True
        try:
            uuids = [str(s.uuid).lower() for s in services]
        except Exception:  # noqa: BLE001
            return True
        return any("fe95" in u for u in uuids)

    async def connect(self, attempts: int = 3):

        _LOGGER.info("Connecting to %s...", self.mac)
        self._disconnected = False
        last_exc = None
        for attempt in range(1, attempts + 1):
            device = await self._find_device()
            if device is None:
                last_exc = ConnectionError(
                    f"Không quét thấy thiết bị {self.mac}(củ sạc có thể đang tiết kiệm điện / bị thiết bị khác giữ kết nối)")
                _LOGGER.warning("Lần %d/%d: %s", attempt, attempts, last_exc)
                await asyncio.sleep(1.0)
                continue

            self.client = BleakClient(
                device,
                timeout=25.0,
                winrt={"use_cached_services": False},
            )
            await self.client.connect()
            if self._has_miot_service():
                break

            _LOGGER.warning("Lần %d/%d: đã nối nhưng GATT không có dịch vụ Mi (0xFE95), kết nối lại",
                            attempt, attempts)
            last_exc = ConnectionError(
                "Đã nối nhưng không đọc được dịch vụ Mi (0xFE95), thường do cache Bluetooth hoặc củ sạc lỗi Bluetooth"
                "(rút cắm lại nguồn để khôi phục)")
            try:
                await self.client.disconnect()
            except Exception:  # noqa: BLE001
                pass
            self.client = None
            await asyncio.sleep(1.5)
        if self.client is None:
            raise last_exc or ConnectionError(f"Kết nối {self.mac} thất bại")
        # NOTE: Bleak 3.x removed set_disconnected_callback / on_disconnect — there
        # is no callback API. Link loss is instead detected in the main loop by
        # polling `client.is_connected` (Bleak 3.x keeps it updated from BlueZ
        # Disconnected events) plus the last_notify watchdog.
        # Bleak (>=0.20, here 3.0.x) auto-negotiates MTU during connect; there is
        # no manual _acquire_mtu() anymore. Read the negotiated value for
        # diagnostics. A small MTU (23) fragments port push frames — log it so
        # we can monitor, but accept whatever the device/backend negotiated.
        self._mtu = getattr(self.client, 'mtu_size', 23)

        _LOGGER.info("Negotiated MTU=%d", self._mtu)


        for q in self._notify_queues.values():
            while not q.empty():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    break


        subscribed = 0
        for char, name in [
            (CHAR_CMD_RECV, "cmd_recv"),
            (CHAR_CMD_SEND, "cmd_send"),
            (CHAR_DEVICE_INFO, "dev_info"),
        ]:
            try:
                await self.client.start_notify(char, self._make_notify_handler(name))
                subscribed += 1
            except Exception as e:
                _LOGGER.warning("Failed to subscribe %s: %s", name, e)


        try:
            await self.client.start_notify(CHAR_AUTH_DATA, self._make_notify_handler("auth_data"))
            subscribed += 1
        except Exception as e:
            _LOGGER.warning("Failed to subscribe auth_data: %s", e)

        if subscribed == 0:


            try:
                await self.client.disconnect()
            except Exception:  # noqa: BLE001
                pass
            self.client = None
            raise ConnectionError(
                "Đăng ký mọi kênh Mi đều thất bại (bảng GATT thiếu), cần kết nối lại")

        _LOGGER.info("Notification channels subscribed (deferred auth_ctrl)")

        return True

    async def stop_all_notifications(self):

        chars_to_stop = []
        for name in ("auth_ctrl", "auth_data", "cmd_send", "cmd_recv", "dev_info"):
            if name in self._notify_queues:
                chars_to_stop.append(name)

        for name in chars_to_stop:
            char_uuid = {
                "auth_ctrl": CHAR_AUTH_CTRL,
                "auth_data": CHAR_AUTH_DATA,
                "cmd_send": CHAR_CMD_SEND,
                "cmd_recv": CHAR_CMD_RECV,
                "dev_info": CHAR_DEVICE_INFO,
            }.get(name)
            if char_uuid and self.client and self.client.is_connected:
                try:
                    await self.client.stop_notify(char_uuid)
                except Exception:
                    pass

            q = self._notify_queues.pop(name, None)
            if q:
                while not q.empty():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        break

    async def disconnect(self):

        await self.stop_all_notifications()
        if self.client and self.client.is_connected:
            await self.client.disconnect()
            _LOGGER.info("Disconnected")

    async def read_device_info(self):

        _LOGGER.info("Reading device info...")


        try:
            await self.client.start_notify(CHAR_DEVICE_INFO, self._make_notify_handler("dev_info"))
        except Exception as e:
            _LOGGER.debug("dev_info notify already subscribed: %s", e)


        await self.client.write_gatt_char(CHAR_DEVICE_INFO, bytes([0x00]), response=False)
        data = await self.wait_notify("dev_info")
        if data:
            version = data[1] if len(data) > 1 else 0
            sub_ver = data[2] if len(data) > 2 else 0
            _LOGGER.info("Protocol version: v%d.%d", version, sub_ver)


        await self.client.write_gatt_char(CHAR_DEVICE_INFO, bytes([0x03]), response=False)
        data = await self.wait_notify("dev_info")
        if data and len(data) > 2:
            chip_name = data[2:2 + data[1]].decode("ascii", errors="replace")
            self.device_model = f"njcuk.fitting.ad1204_{chip_name}"
            _LOGGER.info("Chip (model): %s -> %s", chip_name, self.device_model)


        try:
            fw_data = await self.client.read_gatt_char(CHAR_FW_VERSION)
            fw_str = fw_data.rstrip(b'\x00').decode("ascii", errors="replace")
            self.firmware_version = fw_str
            _LOGGER.info("Firmware: %s", fw_str)
        except Exception as e:
            self.firmware_version = ""
            _LOGGER.warning("Failed to read firmware version: %s", e)

        await self.client.stop_notify(CHAR_DEVICE_INFO)

    async def authenticate(self):

        return await self._try_authenticate()

    async def _try_authenticate(self):

        _LOGGER.info("[*] Bắt đầu xác thực MiOT BLE...")


        _LOGGER.info("  [1/5] Khởi tạo thiết bị (0xa4)...")

        queue = self._notify_queues.get("auth_data")
        if queue:
            while not queue.empty():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

        await self.client.write_gatt_char(CHAR_AUTH_CTRL, bytes([0xa4]), response=False)
        init_resp = await self.wait_notify("auth_data", timeout=3.0)
        if not init_resp:
            _LOGGER.warning("  [!] Không nhận được phản hồi khởi tạo")
            return False
        _LOGGER.debug("  Phản hồi khởi tạo: %s", init_resp.hex())


        ack = bytearray(init_resp)
        if len(ack) >= 3:
            ack[2] = ack[2] + 1
        await self.client.write_gatt_char(CHAR_AUTH_DATA, bytes(ack), response=False)


        key_data = await self.wait_notify("auth_data", timeout=5.0)
        if key_data:
            _LOGGER.debug("  Dữ liệu trao đổi khoá: %d bytes", len(key_data))


        is_desync = (
            key_data
            and len(key_data) < 20
            and len(key_data) >= 3
            and key_data[2] == 0x04
        )
        if is_desync:
            _LOGGER.warning("  [!] Trạng thái thiết bị lệch (key_data=%d bytes, byte[2]=0x%02x), chờ khôi phục...",
                            len(key_data), key_data[2])


            deadline = asyncio.get_running_loop().time() + 12
            for _ in range(3):
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                try:
                    extra = await self.wait_notify("auth_data", timeout=remaining)
                    if extra and len(extra) >= 20 and extra[2] == 0x04:
                        _LOGGER.info("  Nhận dữ liệu key exchange đến trễ: %d bytes", len(extra))
                        key_data = extra
                        break
                except asyncio.TimeoutError:
                    continue  # retry until deadline
                except Exception:
                    break
            else:
                _LOGGER.warning("  [!] Thiết bị chưa khôi phục, bỏ lần xác thực này")
                return False
        elif not key_data:
            _LOGGER.warning("  [!] Không nhận được dữ liệu trao đổi khoá")
            return False


        pad_len = max(0, len(key_data) - 4)
        placeholder = bytes([0x00, 0x00, 0x05, 0x01]) + bytes([0xf2] * pad_len)
        await self.client.write_gatt_char(CHAR_AUTH_DATA, placeholder, response=False)


        for drain_wait in (0.3, 0.3):
            await asyncio.sleep(drain_wait)
            queue = self._notify_queues.get("auth_data")
            if queue:
                while not queue.empty():
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break


        try:
            await self.client.start_notify(CHAR_AUTH_CTRL, self._make_notify_handler("auth_ctrl"))
            _LOGGER.debug("  [2/5] Subscribed auth_ctrl (0x0010)")
        except Exception as e:
            _LOGGER.debug("  [2/5] auth_ctrl subscribe: %s", e)
        _LOGGER.info("  [2/5] Gửi lệnh đăng nhập (CMD_LOGIN=0x24)...")
        await asyncio.sleep(0.05)
        CMD_LOGIN = bytes([0x24, 0x00, 0x00, 0x00])
        await self.client.write_gatt_char(CHAR_AUTH_CTRL, CMD_LOGIN, response=False)


        _LOGGER.info("  [3/5] Gửi khoá ngẫu nhiên...")
        rand_key = secrets.token_bytes(16)

        CMD_SEND_KEY = bytes([0x00, 0x00, 0x00, 0x0b, 0x01, 0x00])
        await self.client.write_gatt_char(CHAR_AUTH_DATA, CMD_SEND_KEY, response=False)


        for _retry in range(5):
            data = await self.wait_notify("auth_data", timeout=3.0)
            if data == bytes([0x00, 0x00, 0x01, 0x01]):
                break
            if data:
                _LOGGER.debug("  [Phase B] skipped %d bytes (expecting RCV_RDY)", len(data))
        else:
            _LOGGER.warning("  [!] Không nhận được RCV_RDY sau khi thử lại")
            return False


        await self.client.write_gatt_char(
            CHAR_AUTH_DATA, bytes([0x01, 0x00]) + rand_key, response=False)


        data = await self.wait_notify("auth_data", timeout=3.0)
        if not data or data != bytes([0x00, 0x00, 0x01, 0x00]):
            _LOGGER.warning("  [!] Không nhận được RCV_OK, got: %s", data.hex() if data else 'None')
            return False


        _LOGGER.info("  [4/5] Nhận phản hồi thiết bị...")
        dev_random = await self._recv_auth_response("auth_data", "Khoá thiết bị")
        if not dev_random or len(dev_random) < 16:
            _LOGGER.warning("  [!] Khoá thiết bị không hợp lệ: %d bytes", len(dev_random) if dev_random else 0)
            return False
        dev_random = dev_random[:16]


        dev_hmac_info = await self._recv_auth_response("auth_data", "HMAC thiết bị")
        if not dev_hmac_info or len(dev_hmac_info) < 32:
            _LOGGER.warning("  [!] HMAC thiết bị không hợp lệ: %d bytes", len(dev_hmac_info) if dev_hmac_info else 0)
            return False
        dev_hmac_info = dev_hmac_info[:32]


        salt = rand_key + dev_random
        salt_inv = dev_random + rand_key


        derived = HKDF(
            algorithm=hashes.SHA256(),
            length=64,
            salt=salt,
            info=b"mible-login-info",
            backend=default_backend()
        ).derive(self.token)

        self._session_keys = {
            'dev_key': derived[0:16],
            'app_key': derived[16:32],
            'dev_iv': derived[32:36],
            'app_iv': derived[36:40],
        }
        _LOGGER.info("  Đã tạo khoá phiên")
        _LOGGER.debug("  app_key=%s app_iv=%s",
                      self._session_keys['app_key'].hex(),
                      self._session_keys['app_iv'].hex())


        hmac_dev = CryptoHMAC(self._session_keys['dev_key'], algorithm=hashes.SHA256())
        hmac_dev.update(salt_inv)
        expected_dev_hmac = hmac_dev.finalize()

        if not hmac.compare_digest(expected_dev_hmac, dev_hmac_info):
            _LOGGER.error("  [!] Xác minh HMAC thiết bị thất bại!")
            return False
        _LOGGER.info("  [+] Xác minh HMAC thiết bị thành công!")


        hmac_app = CryptoHMAC(self._session_keys['app_key'], algorithm=hashes.SHA256())
        hmac_app.update(salt)
        our_hmac = hmac_app.finalize()

        _LOGGER.info("  [5/5] Gửi xác nhận xác thực...")
        CMD_SEND_INFO = bytes([0x00, 0x00, 0x00, 0x0a, 0x01, 0x00])
        await self.client.write_gatt_char(CHAR_AUTH_DATA, CMD_SEND_INFO, response=False)


        data = await self.wait_notify("auth_data", timeout=3.0)
        if not data or data != bytes([0x00, 0x00, 0x01, 0x01]):
            _LOGGER.warning("  [!] Không nhận được RCV_RDY, got: %s", data.hex() if data else 'None')
            return False


        frame = bytes([0x01, 0x00]) + our_hmac
        await self.client.write_gatt_char(CHAR_AUTH_DATA, frame, response=False)


        data = await self.wait_notify("auth_data", timeout=3.0)
        _LOGGER.debug("  Phase5 ACK: %s", data.hex() if data else 'None')


        # R: challenge (0x0d, 16B)  → W: keepalive
        # R: response  (0x0c, 32B)  → W: keepalive → W: ACK → R: RCV_RDY
        # W: second auth response (0x0c, 32B) → R: RCV_OK
        try:
            deadline = asyncio.get_running_loop().time() + 8.0
            challenge_data = None
            response_data = None


            while asyncio.get_running_loop().time() - deadline < 0:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                data = await self.wait_notify("auth_data", timeout=min(remaining, 3.0))
                if not data:
                    continue
                _LOGGER.debug("  Phase6 auth_data: %s", data.hex())

                # Challenge: 00 00 02 0d [16B]
                if len(data) >= 3 and data[2] == 0x0d:
                    challenge_data = data
                    _LOGGER.debug("  Phase6: challenge received (%dB)", len(data))

                    await self.client.write_gatt_char(
                        CHAR_AUTH_DATA, bytes([0x00, 0x00, 0x03, 0x00]), response=False)

                # Response: 00 00 02 0c [32B]
                elif len(data) >= 3 and data[2] == 0x0c:
                    response_data = data
                    _LOGGER.debug("  Phase6: response received (%dB)", len(data))

                    await self.client.write_gatt_char(
                        CHAR_AUTH_DATA, bytes([0x00, 0x00, 0x03, 0x00]), response=False)


                    await self.client.write_gatt_char(
                        CHAR_AUTH_DATA, bytes([0x00, 0x00, 0x00, 0x0a, 0x01, 0x00]), response=False)

                # RCV_RDY: 00 00 01 01
                elif data == bytes([0x00, 0x00, 0x01, 0x01]):
                    _LOGGER.debug("  Phase6: RCV_RDY received")
                    break


                elif data == bytes([0x00, 0x00, 0x01, 0x00]):
                    _LOGGER.debug("  Phase6: RCV_OK, skipping to auth_ctrl")
                    break


            if response_data:

                auth_resp_payload = bytes([0x01, 0x00, 0x0c]) + response_data[3:]
                _LOGGER.debug("  Phase6: sending 2nd auth response (%dB)", len(auth_resp_payload))
                await self.client.write_gatt_char(
                    CHAR_AUTH_DATA, auth_resp_payload, response=False)


                data = await self.wait_notify("auth_data", timeout=3.0)
                _LOGGER.debug("  Phase6: post-response ACK: %s", data.hex() if data else 'None')

        except asyncio.TimeoutError:
            _LOGGER.debug("  Phase6: timeout (may be OK)")
        except Exception as e:
            _LOGGER.debug("  Phase6: error %s (continuing)", e)


        result = await self.wait_notify("auth_ctrl", timeout=5.0)
        if result:
            frm = result[0]
            if frm == 0x21:
                _LOGGER.info("  [+] Xác thực thành công! (Login OK)")
                self.authenticated = True
                await self._setup_cmd_channel()
            elif frm == 0x11:
                _LOGGER.info("  [+] Kích hoạt thành công!")
                self.authenticated = True
                await self._setup_cmd_channel()
            elif frm == 0x23:
                _LOGGER.error("  [!] Đăng nhập thất bại (Login Failed)")
            elif frm == 0x12:
                _LOGGER.error("  [!] Kích hoạt thất bại")
            else:
                _LOGGER.warning("  [?] Kết quả không rõ: 0x%02x", frm)
        else:
            _LOGGER.warning("  [!] Không nhận được kết quả xác thực")

        return self.authenticated

    async def _drain_device_push(self):

        self.init_push_frames = []
        _LOGGER.debug("Waiting for device init push...")
        push_count = 0
        start = asyncio.get_running_loop().time()
        max_drain_seconds = 6.0
        max_push_count = 60

        while True:
            if push_count >= max_push_count:
                _LOGGER.debug("Init push limit reached (%d), stopping drain", max_push_count)
                break
            if asyncio.get_running_loop().time() - start >= max_drain_seconds:
                _LOGGER.debug("Init push drain timeout (%.1fs), continuing", max_drain_seconds)
                break

            data = await self.wait_notify("cmd_recv", timeout=0.8)
            if not data:
                break
            push_count += 1

            if data[2] == 0x00 and len(data) >= 6:
                frame_count = min(data[4] + 0x100 * data[5], 100)
                await self.client.write_gatt_char(
                    CHAR_CMD_RECV, bytes([0x00, 0x00, 0x01, 0x01]), response=False)
                deadline = time.monotonic() + 10.0
                for i in range(frame_count):
                    if time.monotonic() >= deadline:
                        break
                    frame = await self.wait_notify("cmd_recv", timeout=min(deadline - time.monotonic(), 3.0))
                    if not frame:
                        break
                await self.client.write_gatt_char(
                    CHAR_CMD_RECV, bytes([0x00, 0x00, 0x01, 0x00]), response=False)
            elif data[2] == 0x02:

                self.init_push_frames.append(data)
                await self.client.write_gatt_char(
                    CHAR_CMD_RECV, bytes([0x00, 0x00, 0x03, 0x00]), response=False)

        _LOGGER.debug("Drained %d push messages, saved %d inline frames",
                      push_count, len(self.init_push_frames))


    def _encrypt(self, plaintext):

        it = self._send_it
        it_bytes = struct.pack('<I', it)
        nonce = self._session_keys['app_iv'] + b'\x00' * 4 + it_bytes

        aes_ccm = AESCCM(self._session_keys['app_key'], tag_length=4)
        ct = aes_ccm.encrypt(nonce, plaintext, None)

        self._send_it += 1
        return it_bytes[:2] + ct

    def decrypt(self, data):

        if len(data) < 6:  # 2 bytes it + 4 bytes minimum tag
            _LOGGER.warning("Decrypt data too short: %d bytes", len(data))
            return None

        # Device sends only the low 16 bits of its incrementing counter in the
        # frame (it_lo + it_hi). Once the device's counter exceeds 65535, its
        # nonce uses high 16 bits != 0 — the old code assumed those were always
        # 0 and decrypt failed. Track the high 16 bits ourselves by detecting
        # low-16-bit wraparound (counter incremented past 0xFFFF).
        it_lo = struct.unpack('<H', data[:2])[0]
        if (it_lo < self._last_dev_it_lo
                and (self._last_dev_it_lo - it_lo) > 32768):
            self._dev_it_hi += 1  # low 16 bits wrapped → high 16 bits carried
        self._last_dev_it_lo = it_lo
        it_bytes = struct.pack('<I', (self._dev_it_hi << 16) | it_lo)
        ct = data[2:]
        nonce = self._session_keys['dev_iv'] + b'\x00' * 4 + it_bytes

        try:
            aes_ccm = AESCCM(self._session_keys['dev_key'], tag_length=4)
            pt = aes_ccm.decrypt(nonce, ct, None)
            return pt
        except Exception as e:
            _LOGGER.warning("Decrypt failed: %s", e)
            return None

    @staticmethod
    def _extract_typed_u8(pt, type_idx, value_idx):

        if not pt or len(pt) <= value_idx:
            return None
        return pt[value_idx]

    async def _setup_cmd_channel(self):

        self._send_it = 0
        self._dev_it_hi = 0      # reset device it rollover tracking (device it restarts at 0)
        self._last_dev_it_lo = 0
        self._miot_seq = 1
        await asyncio.sleep(0.5)
        await self._drain_pending_pushes()
        _LOGGER.info("Command channel ready")


        await self._drain_device_push()

    async def _send_encrypted(self, plaintext):


        self._clear_queue("cmd_send")

        encrypted = self._encrypt(plaintext)


        header = bytes([0x00, 0x00, 0x00, 0x00, 0x01, 0x00])
        await self.client.write_gatt_char(CHAR_CMD_SEND, header, response=False)


        if not await self._await_send_ack(bytes([0x00, 0x00, 0x01, 0x01]), "RCV_RDY"):
            return False


        frame = bytes([0x01, 0x00]) + encrypted
        await self.client.write_gatt_char(CHAR_CMD_SEND, frame, response=False)


        return await self._await_send_ack(bytes([0x00, 0x00, 0x01, 0x00]), "RCV_OK")

    async def _await_send_ack(self, expected, label="ACK", timeout=3.0):

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                _LOGGER.warning("CMD_SEND no %s (timeout)", label)
                return False
            data = await self.wait_notify("cmd_send", timeout=min(remaining, 1.0))
            if not data:
                continue
            if bytes(data) == expected:
                return True
            _LOGGER.debug("CMD_SEND skip frame %s while waiting %s", data.hex(' '), label)

    async def _drain_pending_pushes(self):

        drained = 0
        q = self._notify_queues.get("cmd_recv")
        if not q:
            return 0

        while True:
            try:
                data = q.get_nowait()
            except asyncio.QueueEmpty:
                break

            if data and len(data) >= 4 and data[2] == 0x02:

                await self.client.write_gatt_char(
                    CHAR_CMD_RECV, bytes([0x00, 0x00, 0x03, 0x00]), response=False)
                drained += 1
            elif data and len(data) >= 6 and data[2] == 0x00:

                frame_count = data[4] + 0x100 * data[5]
                if frame_count > 100:
                    _LOGGER.warning("Drain: %d frames exceeds limit, capping at 100", frame_count)
                    frame_count = 100
                await self.client.write_gatt_char(
                    CHAR_CMD_RECV, bytes([0x00, 0x00, 0x01, 0x01]), response=False)
                deadline = time.monotonic() + 10.0
                for _ in range(frame_count):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        frame = await asyncio.wait_for(q.get(), timeout=min(remaining, 2.0))
                    except asyncio.TimeoutError:
                        break
                await self.client.write_gatt_char(
                    CHAR_CMD_RECV, bytes([0x00, 0x00, 0x01, 0x00]), response=False)
                drained += 1

        if drained > 0:
            _LOGGER.debug("Drained %d pending pushes", drained)
        return drained

    @staticmethod
    def _build_miot_tlv(seq: int, siid: int, piid: int, value=None) -> bytes:

        if value is not None:
            opcode = 0x00  # SET
            if value <= 0xFF:
                type_id = 1   # UINT8
                value_bytes = bytes([value & 0xFF])
            else:
                type_id = 5   # UINT32
                value_bytes = value.to_bytes(4, 'little')
        else:
            opcode = 0x02  # GET
            type_id = 1
            value_bytes = bytes([0x00])

        byte_len = len(value_bytes)
        tl = (type_id << 12) | byte_len
        total_len = 11 + byte_len

        return bytes([
            total_len & 0xFF, 0x20, seq, 0x00,
            opcode, 0x01, siid & 0xFF,
            piid & 0xFF, (piid >> 8) & 0xFF,
            tl & 0xFF, (tl >> 8) & 0xFF,
        ]) + value_bytes

    async def send_miot_command(self, siid, piid, value=None):

        if not self.authenticated:
            _LOGGER.warning("Not authenticated, cannot send command")
            return None


        async with self._cmd_lock:
            return await self._send_locked(siid, piid, value)

    async def _send_locked(self, siid, piid, value):

        await self._drain_pending_pushes()

        seq = self._miot_seq
        self._miot_seq = (self._miot_seq + 1) & 0xFF

        plaintext = self._build_miot_tlv(seq, siid, piid, value)
        _LOGGER.debug("%s siid=%d piid=%d value=%s len=%d",
                      "SET" if value is not None else "GET",
                      siid, piid, hex(value) if value is not None else "None",
                      len(plaintext))

        if not await self._send_encrypted(plaintext):
            return None


        if value is not None:
            return await self._recv_set_response(siid, piid, timeout=8.0)
        else:
            return await self._recv_get_response(siid, piid, timeout=8.0)

    async def _recv_set_response(self, siid, piid, timeout=8.0):

        deadline = asyncio.get_running_loop().time() + timeout
        got_ack = False

        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            data = await self.wait_notify("cmd_recv", timeout=min(remaining, 3.0))
            if not data or len(data) < 4:
                if got_ack:
                    break
                continue

            pt, _ = await self._try_decode_inline(data)
            if pt is None:
                continue

            b4 = pt[4]; pt_siid = pt[6] if len(pt) > 6 else -1; pt_piid = pt[7] if len(pt) > 7 else -1

            if b4 == 0x01 and pt_siid == (siid & 0xFF) and pt_piid == (piid & 0xFF):
                got_ack = True
                deadline = asyncio.get_running_loop().time() + 1.0
                continue
            elif b4 == 0x04 and pt_siid == (siid & 0xFF) and pt_piid == (piid & 0xFF):


                val = None

                if len(pt) >= 14:
                    vlen = pt[11] if len(pt) > 11 else 1
                    if vlen >= 4 and len(pt) >= 17:
                        val = int.from_bytes(pt[13:17], 'little')
                    else:
                        val = pt[13] if len(pt) > 13 else None
                return {'piid': piid, 'value': val, 'raw': pt}


            if b4 == 0x04:
                await self._forward_push(pt)
                continue

        if got_ack:


            _LOGGER.debug("SET acknowledged (ACK only)")
            return {'piid': piid, 'value': None, 'raw': None, 'ack_only': True}
        _LOGGER.debug("SET no response")
        return None

    async def _recv_get_response(self, siid, piid, timeout=8.0):

        deadline = asyncio.get_running_loop().time() + timeout

        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            data = await self.wait_notify("cmd_recv", timeout=min(remaining, 3.0))
            if not data or len(data) < 4:
                break

            pt, _ = await self._try_decode_inline(data)
            if pt is None:
                continue

            b4 = pt[4]; pt_siid = pt[6] if len(pt) > 6 else -1; pt_piid = pt[7] if len(pt) > 7 else -1

            if b4 == 0x03 and pt_siid == (siid & 0xFF) and pt_piid == (piid & 0xFF):

                if len(pt) > 10 and (pt[9] or pt[10]):
                    _LOGGER.debug("GET siid=%d piid=%d device error=0x%02x%02x",
                                  siid, piid, pt[9], pt[10])
                    return None
                result_value = None
                if len(pt) >= 14:
                    val_len = pt[11] if len(pt) > 11 else 1
                    if val_len >= 4 and len(pt) >= 17:
                        result_value = int.from_bytes(pt[13:17], 'little')
                    else:
                        result_value = pt[13] if len(pt) > 13 else None
                return {'piid': piid, 'value': result_value, 'raw': pt}

            # Not our GET response. If it's a live push, don't swallow it.


            if b4 == 0x04:
                await self._forward_push(pt)
                continue

        _LOGGER.debug("GET no response")
        return None

    async def _try_decode_inline(self, data):

        if data[2] == 0x02 and len(data) >= 4:
            encrypted_payload = data[4:]
            await self.client.write_gatt_char(
                CHAR_CMD_RECV, bytes([0x00, 0x00, 0x03, 0x00]), response=False)
            pt = self.decrypt(encrypted_payload)
            return (pt, None) if pt and len(pt) >= 8 else (None, None)
        elif data[2] == 0x00 and len(data) >= 6:


            frame_count = min(data[4] + 0x100 * data[5], 100)
            await self.client.write_gatt_char(
                CHAR_CMD_RECV, bytes([0x00, 0x00, 0x01, 0x01]), response=False)
            payload = b''
            deadline = time.monotonic() + 30.0
            for _ in range(frame_count):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                frame = await self.wait_notify("cmd_recv", timeout=min(remaining, 3.0))
                if not frame:
                    break
                payload += frame[2:]
            await self.client.write_gatt_char(
                CHAR_CMD_RECV, bytes([0x00, 0x00, 0x01, 0x00]), response=False)
            if not payload:
                return None, True
            pt = self.decrypt(payload)
            return (pt, None) if pt and len(pt) >= 8 else (None, True)
        return None, None

    async def get_properties(self, props):

        async def fetch_one(siid, piid):
            result = await self.send_miot_command(siid, piid)
            return (siid, piid), result.get('value') if result else None


        results_list = []
        for siid, piid in props:
            try:
                results_list.append(await fetch_one(siid, piid))
            except Exception as exc:
                _LOGGER.warning("get_properties (%d,%d) raised: %s", siid, piid, exc)
                results_list.append(None)

        results = {}
        failed = 0
        for item in results_list:


            if not isinstance(item, tuple) or len(item) != 2:
                failed += 1
                continue
            (siid, piid), value = item
            if isinstance(value, Exception) or value is None:
                failed += 1
            else:
                results[(siid, piid)] = value
        if failed > 0:
            _LOGGER.warning("get_properties: %d/%d properties failed", failed, len(props))
        return results

