
from __future__ import annotations

import logging
import sys
from pathlib import Path

log = logging.getLogger("cuktech.winutil")

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_NAME = "CuktechWidget"


def _command() -> str:
    if getattr(sys, "frozen", False):

        return f'"{sys.executable}" --autostart'
    pythonw = sys.executable.replace("python.exe", "pythonw.exe")
    app_py = Path(__file__).resolve().parent.parent / "app.py"
    return f'"{pythonw}" "{app_py}" --autostart'


def set_autostart(enabled: bool) -> bool:

    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                            winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, _command())
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except FileNotFoundError:
                    pass
        log.info("Tự khởi động → %s", "bật" if enabled else "tắt")
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("Đặt tự khởi động thất bại: %s", exc)
        return False


def is_autostart_enabled() -> bool:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as key:
            winreg.QueryValueEx(key, APP_NAME)
        return True
    except Exception:  # noqa: BLE001
        return False
