"""Cross-platform non-blocking desktop notifications for Windows and macOS."""

from __future__ import annotations

import base64
import platform
import subprocess
import threading
from typing import Any


WINDOWS_APP_USER_MODEL_ID = "PhotoDrive.Gallery"
_AUMID_REGISTERED = False


def _ensure_windows_aumid_registered(*, winreg_mod: Any = None, force: bool = False) -> bool:
    """Register HKCU AppUserModelId so portable Windows builds can display WinRT toasts."""
    global _AUMID_REGISTERED
    if _AUMID_REGISTERED and not force:
        return True
    try:
        reg: Any = winreg_mod
        if reg is None:
            import winreg as _winreg

            reg = _winreg
        key_path = rf"Software\Classes\AppUserModelId\{WINDOWS_APP_USER_MODEL_ID}"
        with reg.CreateKey(reg.HKEY_CURRENT_USER, key_path) as key:
            reg.SetValueEx(key, "DisplayName", 0, reg.REG_SZ, "PhotoDrive Gallery")
        _AUMID_REGISTERED = True
        return True
    except Exception:
        return False


_MACOS_NOTIFY_SCRIPT = (
    "on run argv\n"
    "    display notification (item 2 of argv) with title (item 1 of argv)\n"
    "end run"
)


def build_macos_osascript_command(title: str, message: str) -> list[str]:
    """Build an osascript command passing notification title and message via argv."""
    return ["osascript", "-e", _MACOS_NOTIFY_SCRIPT, "--", str(title or ""), str(message or "")]


def build_windows_toast_script(title: str, message: str) -> str:
    """Build the PowerShell WinRT toast script using PhotoDrive's AppUserModelID."""
    b64_t = base64.b64encode(str(title or "").encode("utf-8")).decode("ascii")
    b64_m = base64.b64encode(str(message or "").encode("utf-8")).decode("ascii")
    return (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;"
        "$template = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
        "$textNodes = $template.GetElementsByTagName('text');"
        f"$t = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{b64_t}'));"
        f"$m = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{b64_m}'));"
        "$textNodes.Item(0).AppendChild($template.CreateTextNode($t)) > $null;"
        "$textNodes.Item(1).AppendChild($template.CreateTextNode($m)) > $null;"
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($template);"
        f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{WINDOWS_APP_USER_MODEL_ID}').Show($toast);"
    )


def notify_desktop(title: str, message: str) -> None:
    """Send a native desktop notification without blocking the caller."""
    def _send() -> None:
        system = platform.system()
        try:
            if system == "Darwin":
                subprocess.run(
                    build_macos_osascript_command(title, message),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                )
            elif system == "Windows":
                _ensure_windows_aumid_registered()
                ps_script = build_windows_toast_script(title, message)
                subprocess.run(
                    ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    timeout=6,
                )
        except Exception:
            pass

    threading.Thread(target=_send, daemon=True).start()


def trigger_power_action(mode: str) -> None:
    """Trigger OS sleep or shutdown after queue completes."""
    if mode not in ("sleep", "shutdown"):
        return

    def _run() -> None:
        system = platform.system()
        try:
            if system == "Windows":
                if mode == "shutdown":
                    subprocess.run(
                        ["shutdown", "/s", "/t", "15", "/c", "DriveFlow da tai xong toan bo file."],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        timeout=10,
                    )
                elif mode == "sleep":
                    subprocess.run(
                        ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        timeout=10,
                    )
            elif system == "Darwin":
                if mode == "shutdown":
                    subprocess.run(
                        ["osascript", "-e", 'tell application "System Events" to shut down'],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                    )
                elif mode == "sleep":
                    subprocess.run(
                        ["pmset", "sleepnow"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                    )
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()
