

from dataclasses import dataclass
from enum import Enum
from typing import Dict, Optional


# ============================================================

# ============================================================
MIJIA_PROTOCOLS: Dict[int, str] = {
    0: "idle",
    1: "5V",
    2: "5V",
    3: "QC",
    4: "AFC",
    5: "FCP",
    6: "SCP",
    7: "PD",
    8: "PPS",
    9: "PPS",
    10: "UFCS",
}


def get_mijia_protocol_name(proto_num: int) -> str:

    return MIJIA_PROTOCOLS.get(proto_num, f"Unknown (0x{proto_num:02X})")


# ============================================================

# ============================================================
class PortType(Enum):
    TYPE_C_12 = "type_c_12"
    TYPE_C_3 = "type_c_3"
    USB_A = "usb_a"


def get_port_type(piid: int) -> PortType:
    if piid in (1, 2):
        return PortType.TYPE_C_12
    elif piid == 3:
        return PortType.TYPE_C_3
    elif piid == 4:
        return PortType.USB_A
    raise ValueError(f"Invalid PIID: {piid}")


# ============================================================

# ============================================================
@dataclass
class RawPortData:

    in_use: bool
    status_raw: int
    code: int
    current_raw: int
    voltage_raw: int

    @property
    def current(self) -> float:
        return self.current_raw / 10.0

    @property
    def voltage(self) -> float:
        return self.voltage_raw / 10.0

    @property
    def power(self) -> float:
        return round(self.voltage * self.current, 1)

    @classmethod
    def from_payload(cls, payload: bytes) -> Optional['RawPortData']:

        if len(payload) < 12:
            return None
        b = payload[-4:]
        return cls(
            in_use=bool(b[0]),
            status_raw=b[0],
            code=b[1],
            current_raw=b[2],
            voltage_raw=b[3],
        )


# ============================================================

# ============================================================
PD_FIXED_VOLTAGES = [5.0, 9.0, 12.0, 15.0, 20.0]


def _fallback_by_voltage(piid: int, voltage: float) -> int:

    if piid == 4:
        return 3 if voltage > 5.5 else 1
    if piid == 3:
        if voltage >= 15.0:
            return 7
        return 3 if voltage >= 8.5 else 1
    # C1/C2
    if voltage <= 5.5:
        return 1
    if any(abs(voltage - v) < 0.25 for v in PD_FIXED_VOLTAGES):
        return 7
    return 8


def estimate_protocol_number(piid: int, raw: 'RawPortData', pdo_data=None,
                             protocol_switches=None,
                             hw_protocol: Optional[int] = None) -> int:

    if hw_protocol is not None and hw_protocol > 0:
        if hw_protocol <= 10:
            return hw_protocol

        mapped = {0x70: 3, 0x80: 7}.get(hw_protocol)
        if mapped:
            return mapped

    return _fallback_by_voltage(piid, raw.voltage)


# ============================================================

# ============================================================

def decode_port_v2(
    piid: int,
    payload: bytes,
    pdo_data=None,
    thresholds=None,
    protocol_switches=None,
    hw_protocol: Optional[int] = None,
) -> Optional[Dict]:

    raw = RawPortData.from_payload(payload)
    if raw is None:
        return None

    is_active = raw.in_use or raw.voltage > 0 or raw.current > 0

    if not is_active:
        protocol = "idle"
        method = "no_load"
    else:
        proto_num = estimate_protocol_number(
            piid, raw, pdo_data, protocol_switches, hw_protocol)
        protocol = get_mijia_protocol_name(proto_num)
        method = f"proto_{proto_num}"

    return {
        "voltage": round(raw.voltage, 1),
        "current": round(raw.current, 1),
        "power": raw.power,
        "active": is_active,
        "status_raw": raw.status_raw,
        "protocol": protocol,
        "_raw_code": f"0x{raw.code:02X}",
        "_proto_num": proto_num if is_active else None,
    }


# ============================================================

# ============================================================
def decode_port(piid, pt, pdo_data=None, protocol_switches=None, hw_protocol=None):

    return decode_port_v2(piid, pt, pdo_data,
                          protocol_switches=protocol_switches,
                          hw_protocol=hw_protocol)
