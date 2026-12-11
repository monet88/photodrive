"""Cross-platform start-at-login (hidden/minimized to tray) helpers."""

from __future__ import annotations

import platform
import plistlib
import sys
from pathlib import Path
from typing import Any

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE_NAME = "DriveFlow"
MAC_PLIST_LABEL = "com.driveflow.app"


def build_autostart_command() -> str:
    """Build the Windows Registry command line to launch DriveFlow hidden in tray."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --minimized'
    main_script = Path(__file__).resolve().parent.parent / "main.py"
    return f'"{sys.executable}" "{main_script}" --minimized'


def _mac_plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{MAC_PLIST_LABEL}.plist"


def is_autostart_enabled() -> bool:
    """Return True if DriveFlow is currently registered to start automatically at login."""
    system = platform.system()
    if system == "Windows":
        try:
            import winreg as _winreg

            reg: Any = _winreg
            with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, reg.KEY_READ) as key:
                val, _ = reg.QueryValueEx(key, RUN_VALUE_NAME)
                return bool(str(val or "").strip())
        except FileNotFoundError:
            return False
        except Exception:
            return False
    if system == "Darwin":
        return _mac_plist_path().exists()
    return False


def set_autostart(enabled: bool) -> bool:
    """Register or remove DriveFlow auto-start at OS login (minimized to tray)."""
    system = platform.system()
    if system == "Windows":
        try:
            import winreg as _winreg

            reg: Any = _winreg
            with reg.CreateKeyEx(
                reg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, reg.KEY_SET_VALUE
            ) as key:
                if enabled:
                    reg.SetValueEx(
                        key, RUN_VALUE_NAME, 0, reg.REG_SZ, build_autostart_command()
                    )
                else:
                    try:
                        reg.DeleteValue(key, RUN_VALUE_NAME)
                    except FileNotFoundError:
                        pass
            return True
        except Exception:
            return False

    if system == "Darwin":
        plist_path = _mac_plist_path()
        try:
            if enabled:
                plist_path.parent.mkdir(parents=True, exist_ok=True)
                args = (
                    [sys.executable, "--minimized"]
                    if getattr(sys, "frozen", False)
                    else [sys.executable, str(Path(__file__).resolve().parent.parent / "main.py"), "--minimized"]
                )
                payload = {
                    "Label": MAC_PLIST_LABEL,
                    "ProgramArguments": args,
                    "RunAtLoad": True,
                }
                with plist_path.open("wb") as f:
                    plistlib.dump(payload, f)
            else:
                plist_path.unlink(missing_ok=True)
            return True
        except Exception:
            return False

    return False
