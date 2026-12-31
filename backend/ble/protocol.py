

import io
import logging
import os
import secrets
import sys

_LOGGER = logging.getLogger("cuktech_ble")


def fix_windows_console():
    """Fix Windows console Chinese character encoding (call from CLI entrypoint only)."""
    if sys.platform == 'win32':
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace', line_buffering=True)
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace', line_buffering=True)

try:
    from bleak import BleakClient, BleakScanner
except ImportError as exc:
    BleakClient = None
    BleakScanner = None
    _BLEAK_IMPORT_ERROR = exc
else:
    _BLEAK_IMPORT_ERROR = None

try:
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from cryptography.hazmat.primitives.hmac import HMAC as CryptoHMAC
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.backends import default_backend
    from cryptography.hazmat.primitives.ciphers.aead import AESCCM
except ImportError as exc:
    HKDF = None
    CryptoHMAC = None
    hashes = None
    default_backend = None
    AESCCM = None
    _CRYPTO_IMPORT_ERROR = exc
else:
    _CRYPTO_IMPORT_ERROR = None


def mac_str_to_bytes(mac_str):

    parts = mac_str.replace("-", ":").split(":")
    return bytes([int(p, 16) for p in reversed(parts)])


def require_runtime_dependencies():
    """Raise a clear error if optional BLE runtime dependencies are missing."""
    missing = []
    try:
        import bleak
    except ImportError:
        missing.append("bleak")
    try:
        import cryptography
    except ImportError:
        missing.append("cryptography")
    if missing:
        raise RuntimeError(
            "Missing runtime dependencies: "
            + ", ".join(missing)
            + ". Install them with `python -m pip install -e .`."
        )


# ============================================================
# Device configuration
# ============================================================
PLACEHOLDER_DEVICE_MAC = "AA:BB:CC:DD:EE:FF"


def _env_hex_bytes(name, default_hex, expected_len):
    """Read a fixed-size hex value from the environment."""
    value = os.environ.get(name, "").strip()
    if not value:
        return bytes.fromhex(default_hex)
    try:
        raw = bytes.fromhex(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be a hex string") from exc
    if len(raw) != expected_len:
        raise ValueError(f"{name} must decode to {expected_len} bytes")
    return raw


DEVICE_MAC = os.environ.get("CUKTECH_DEVICE_MAC", PLACEHOLDER_DEVICE_MAC).strip() or PLACEHOLDER_DEVICE_MAC
DEVICE_TOKEN = _env_hex_bytes("CUKTECH_DEVICE_TOKEN", "000000000000000000000000", 12)
DEVICE_BLE_KEY = _env_hex_bytes("CUKTECH_DEVICE_BLE_KEY", "00000000000000000000000000000000", 16)
PRODUCT_ID = 0x660e  # 26126


HANDLE_DEVICE_INFO = 0x001f
HANDLE_AUTH_CTRL = 0x000d
HANDLE_AUTH_DATA = 0x0010
HANDLE_CMD_SEND = 0x0019
HANDLE_CMD_RECV = 0x001c
HANDLE_FW_VERSION = 0x0008

# GATT Characteristic UUIDs (16-bit short UUIDs under 0xFE95 service)
UUID_FE95 = "0000fe95-0000-1000-8000-00805f9b34fb"
CHAR_DEVICE_INFO = "0000001c-0000-1000-8000-00805f9b34fb"
CHAR_AUTH_CTRL = "00000010-0000-1000-8000-00805f9b34fb"
CHAR_AUTH_DATA = "00000019-0000-1000-8000-00805f9b34fb"
CHAR_CMD_SEND = "0000001a-0000-1000-8000-00805f9b34fb"
CHAR_CMD_RECV = "0000001b-0000-1000-8000-00805f9b34fb"
CHAR_FW_VERSION = "00000004-0000-1000-8000-00805f9b34fb"

# CCCD handles (kept for reference, Bleak handles these automatically)
CCCD_DEVICE_INFO = 0x0020
CCCD_AUTH_DATA = 0x0011
CCCD_AUTH_CTRL_NOTIFY = 0x000e
CCCD_CMD_SEND = 0x001a
CCCD_CMD_RECV = 0x001d


SIID_CHARGER = 2


PIID_NAMES = {
    1: 'Dữ liệu cổng C1', 2: 'Dữ liệu cổng C2', 3: 'Dữ liệu cổng C3', 4: 'Dữ liệu cổng A',
    5: 'Chế độ sạc', 6: 'Thời gian tắt màn', 7: 'Điều khiển giao thức', 8: 'Cài đặt hẹn giờ',
    9: 'Hẹn giờ C1', 10: 'Hẹn giờ C2', 11: 'Hẹn giờ C3', 12: 'Hẹn giờ A',
    13: 'Ngôn ngữ', 14: 'Giao diện vào', 15: 'USB-A dòng nhỏ', 16: 'Điều khiển cổng',
    17: 'Không rõ-17', 18: 'Không rõ-18', 19: 'Tắt màn khi rảnh', 20: 'Khoá hướng màn',
}

PIID_DISPLAY = {
    5:  {1: 'Chế độ AI', 2: 'Hệ sinh thái', 3: 'Một cổng', 4: 'Cân bằng'},
    6:  {1: '5 phút', 2: '10 phút', 3: '30 phút', 4: 'Luôn sáng', 5: '1 phút'},
    13: {0: 'English', 1: 'Tiếng Trung'},
    15: {0: 'Tắt', 1: 'Bật'},
    19: {0: 'Tắt', 1: 'Bật'},
    20: {0: 'Tắt', 1: 'Bật'},
}

# Settings PIIDs that can be read via GET command
READABLE_SETTINGS_PIIDS = [5, 6, 8, 9, 10, 11, 12, 13, 15, 16, 17, 18, 19, 20, 21]

TIMER_PORTS = {'c1': 9, 'c2': 10, 'c3': 11, 'a': 12}


PORT_BITS = {'c1': 0, 'c2': 1, 'c3': 2, 'a': 3}

PROTOCOL_NAMES = {
    0x01: "PD", 0x03: "PD", 0x04: "PD", 0x05: "PD", 0x06: "PD",
    0x07: "PD Fixed", 0x08: "PD PPS", 0x0a: "PD", 0x0b: "PD",
    0x30: "PD", 0x60: "USB-A", 0x70: "QC", 0x80: "PD",
}

PD_FIXED_VOLTAGES = {5.0, 9.0, 12.0, 15.0, 20.0}

PDO_KIND_BY_HIGH_BYTE = {
    0x07: "PD Fixed",
    0x08: "PD PPS",
}


