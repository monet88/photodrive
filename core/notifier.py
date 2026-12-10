"""Cross-platform non-blocking desktop notifications for Windows and macOS."""

from __future__ import annotations

import platform
import subprocess
import threading


def notify_desktop(title: str, message: str) -> None:
    """Send a native desktop notification without blocking the caller."""
    def _send() -> None:
        system = platform.system()
        try:
            if system == "Darwin":
                safe_t = title.replace('"', '\\"')
                safe_m = message.replace('"', '\\"')
                subprocess.run(
                    ["osascript", "-e", f'display notification "{safe_m}" with title "{safe_t}"'],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                )
            elif system == "Windows":
                safe_t = title.replace("'", "''")
                safe_m = message.replace("'", "''")
                ps_script = (
                    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;"
                    "$template = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
                    "$textNodes = $template.GetElementsByTagName('text');"
                    f"$textNodes.Item(0).AppendChild($template.CreateTextNode('{safe_t}')) > $null;"
                    f"$textNodes.Item(1).AppendChild($template.CreateTextNode('{safe_m}')) > $null;"
                    "$toast = [Windows.UI.Notifications.ToastNotification]::new($template);"
                    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Drive Downloader').Show($toast);"
                )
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
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                elif mode == "sleep":
                    subprocess.run(
                        ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
            elif system == "Darwin":
                if mode == "shutdown":
                    subprocess.run(["osascript", "-e", 'tell application "System Events" to shut down'])
                elif mode == "sleep":
                    subprocess.run(["pmset", "sleepnow"])
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()
