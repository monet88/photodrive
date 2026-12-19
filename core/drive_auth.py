"""Google Drive OAuth 2.0, Multi-Account switcher, and API Key authentication manager."""

from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Optional, cast

import requests
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow, WSGITimeoutError
from googleapiclient.discovery import build

from core.config import atomic_write_json, get_config_dir

SCOPES = ["https://www.googleapis.com/auth/drive"]
OAUTH_LOCAL_SERVER_TIMEOUT_SEC = 180


def _legacy_account_key(email: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._@-]+", "_", (email or "").strip().lower())
    return cleaned or "default"


def _safe_account_key(email: str) -> str:
    norm = (email or "").strip().lower()
    if not norm:
        return "default"
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:8]
    cleaned = re.sub(r"[^a-zA-Z0-9._@-]+", "_", norm)
    return f"{cleaned}_{digest}"


def _is_invalid_grant_error(exc: BaseException) -> bool:
    if isinstance(exc, (requests.RequestException, OSError, TimeoutError, ConnectionError)):
        return False
    msg = str(exc).lower()
    if "invalid_grant" in msg or "token has been expired or revoked" in msg:
        return True
    if isinstance(exc, RefreshError):
        if "revoked" in msg:
            return True
        for arg in getattr(exc, "args", ()):
            if isinstance(arg, dict) and str(arg.get("error") or "").lower() == "invalid_grant":
                return True
    return False


class DriveAuthManager:
    """Manages multi-account OAuth2 credentials, token refresh, and thread-local Drive API clients."""

    def __init__(self, project_root: Path | None = None) -> None:
        self.config_dir = get_config_dir()
        self.credentials_path = self.config_dir / "credentials.json"
        self.token_path = self.config_dir / "token.json"
        self.accounts_dir = self.config_dir / "accounts"
        self.accounts_index_path = self.config_dir / "accounts_index.json"
        self.project_root = project_root or Path(__file__).resolve().parent.parent
        self._lock = threading.Lock()
        self._refresh_locks_guard = threading.Lock()
        self._account_refresh_locks: dict[str, threading.Lock] = {}
        self._thread_local = threading.local()
        self._creds: Optional[Credentials] = None
        self._active_email: str = ""
        self._account_creds: dict[str, Credentials] = {}
        self._account_profiles: dict[str, dict[str, str]] = {}
        self._account_order: list[str] = []
        self._last_refresh_ts: dict[str, float] = {}
        self._revoked_accounts: set[str] = set()

        # Auto-adopt credentials.json if bundled in project root
        bundled = self.project_root / "credentials.json"
        if not self.credentials_path.exists() and bundled.exists():
            shutil.copy2(bundled, self.credentials_path)

        self._load_cached_token()

    def _account_token_path(self, email: str, *, for_read: bool = False) -> Path:
        norm = (email or "").strip().lower()
        hashed = self.accounts_dir / f"{_safe_account_key(norm)}.json"
        # Only fall back to legacy unhashed path when no special char was substituted (prevents a+1 vs a_1 cross-read).
        if for_read and not hashed.exists() and _legacy_account_key(norm) == norm:
            legacy = self.accounts_dir / f"{norm}.json"
            if legacy.exists():
                return legacy
        return hashed

    def _save_accounts_index(self) -> None:
        try:
            payload = {
                "active_email": self._active_email,
                "accounts": [
                    self._account_profiles.get(em, {"email": em, "name": ""})
                    for em in self._account_order
                    if em in self._account_profiles
                ],
            }
            atomic_write_json(self.accounts_index_path, payload, indent=2, mode=0o600)
        except Exception:
            pass

    def _save_token(self, creds: Credentials, email: str = "") -> None:
        target_email = (email or "").strip().lower()
        token_data = json.loads(creds.to_json())
        if target_email:
            atomic_write_json(self._account_token_path(target_email), token_data, indent=2, mode=0o600)
            if target_email == self._active_email:
                atomic_write_json(self.token_path, token_data, indent=2, mode=0o600)
        elif not self._active_email:
            atomic_write_json(self.token_path, token_data, indent=2, mode=0o600)
        else:
            raise ValueError("Refusing to save token without email while an active account is set.")

    def _load_creds_file(
        self,
        path: Path,
        persist_email: str = "",
        *,
        allow_refresh: bool = True,
    ) -> Optional[Credentials]:
        if not path.exists():
            return None
        try:
            creds = Credentials.from_authorized_user_file(str(path), SCOPES)
            if not creds:
                return None
            if creds.expired and creds.refresh_token:
                if allow_refresh:
                    creds.refresh(Request())
                    self._save_token(creds, email=persist_email)
                else:
                    return creds
            if creds.valid:
                return creds
        except Exception:
            return None
        return None

    def _load_cached_token(self) -> None:
        loaded_from_index = False
        if self.accounts_index_path.exists():
            try:
                raw = json.loads(self.accounts_index_path.read_text(encoding="utf-8"))
                active = str(raw.get("active_email") or "").strip().lower()
                for entry in raw.get("accounts") or []:
                    if not isinstance(entry, dict):
                        continue
                    em = str(entry.get("email") or "").strip().lower()
                    if not em:
                        continue
                    tp_read = self._account_token_path(em, for_read=True)
                    tp_hashed = self._account_token_path(em)
                    creds = self._load_creds_file(tp_read, persist_email=em)
                    if creds is not None:
                        if tp_read != tp_hashed:
                            self._save_token(creds, email=em)
                            try:
                                tp_read.unlink(missing_ok=True)
                            except OSError:
                                pass
                        self._account_creds[em] = creds
                        self._account_profiles[em] = {
                            "email": em,
                            "name": str(entry.get("name") or ""),
                        }
                        if em not in self._account_order:
                            self._account_order.append(em)
                if active and active in self._account_creds:
                    self._active_email = active
                    self._creds = self._account_creds[active]
                elif self._account_order:
                    first = self._account_order[0]
                    self._active_email = first
                    self._creds = self._account_creds[first]
                loaded_from_index = bool(self._account_creds)
            except Exception:
                loaded_from_index = False

        if not loaded_from_index and self.token_path.exists():
            creds = self._load_creds_file(self.token_path)
            self._creds = creds

    def _ensure_active_indexed(self) -> None:
        """Lazily fetch & index legacy token.json account metadata once connected."""
        with self._lock:
            if not self._creds or not self._creds.valid:
                return
            if self._active_email and self._active_email in self._account_profiles:
                return
            creds = self._creds
        try:
            svc = build("drive", "v3", credentials=creds, cache_discovery=False)
            about = svc.about().get(fields="user(displayName,emailAddress)").execute()
            user = about.get("user", {})
            email = str(user.get("emailAddress") or "").strip().lower()
            name = str(user.get("displayName") or "")
            if email:
                with self._lock:
                    self._active_email = email
                    self._account_creds[email] = creds
                    self._account_profiles[email] = {"email": email, "name": name}
                    if email not in self._account_order:
                        self._account_order.insert(0, email)
                    self._save_token(creds, email=email)
                    self._save_accounts_index()
        except Exception:
            pass

    def has_client_secret(self) -> bool:
        return self.credentials_path.exists()

    def get_active_email(self) -> str:
        with self._lock:
            return self._active_email

    def _get_account_refresh_lock(self, key: str) -> threading.Lock:
        with self._refresh_locks_guard:
            lock = self._account_refresh_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._account_refresh_locks[key] = lock
            return lock

    def _ensure_valid_creds(self, email: str = "") -> Optional[Credentials]:
        with self._lock:
            target = (email or self._active_email or "").strip().lower()
            if not target or target == self._active_email:
                creds = self._creds
                target = self._active_email
            else:
                creds = self._account_creds.get(target)
                if (
                    creds is None
                    and target
                    and target in self._account_profiles
                    and target not in self._revoked_accounts
                ):
                    tp = self._account_token_path(target, for_read=True)
                    if tp.exists():
                        creds = self._load_creds_file(tp, persist_email=target, allow_refresh=False)
                        if creds is not None:
                            self._account_creds[target] = creds
            if creds is None:
                return None
            if not (creds.expired and creds.refresh_token):
                return creds if creds.valid else None
            key = target or "__active__"

        acct_lock = self._get_account_refresh_lock(key)
        with acct_lock:
            with self._lock:
                if not target or target == self._active_email:
                    creds = self._creds
                else:
                    creds = self._account_creds.get(target)
                if creds is None:
                    return None
                if not (creds.expired and creds.refresh_token):
                    return creds if creds.valid else None

            try:
                creds.refresh(Request())
            except Exception as exc:
                if _is_invalid_grant_error(exc):
                    self._quarantine_revoked(target)
                return None

            with self._lock:
                still_registered = (
                    (not target and self._creds is creds)
                    or (
                        bool(target)
                        and (
                            self._account_creds.get(target) is creds
                            or (target == self._active_email and self._creds is creds)
                        )
                    )
                )
                if not still_registered:
                    return None
                self._save_token(creds, email=target)
                self._last_refresh_ts[key] = time.monotonic()
            return creds if creds.valid else None

    def _unlink_account_tokens_locked(self, target_key: str) -> None:
        self._account_token_path(target_key).unlink(missing_ok=True)
        legacy_key = _legacy_account_key(target_key)
        if legacy_key not in self._account_order:
            (self.accounts_dir / f"{legacy_key}.json").unlink(missing_ok=True)

    def _quarantine_revoked(self, target: str) -> None:
        with self._lock:
            target_key = (target or "").strip().lower()
            if not target_key:
                self._creds = None
                self._active_email = ""
                try:
                    self.token_path.unlink(missing_ok=True)
                except OSError:
                    pass
                self._thread_local = threading.local()
                self._save_accounts_index()
                return

            self._account_creds.pop(target_key, None)
            self._account_profiles.pop(target_key, None)
            self._last_refresh_ts.pop(target_key, None)
            if target_key in self._account_order:
                self._account_order.remove(target_key)
            self._revoked_accounts.add(target_key)
            try:
                self._unlink_account_tokens_locked(target_key)
            except OSError:
                pass

            if target_key == self._active_email:
                if self._account_order:
                    nxt = self._account_order[0]
                    self._active_email = nxt
                    self._creds = self._account_creds.get(nxt)
                    if self._creds is not None:
                        self._save_token(self._creds, email=nxt)
                    else:
                        try:
                            self.token_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                else:
                    self._active_email = ""
                    self._creds = None
                    try:
                        self.token_path.unlink(missing_ok=True)
                    except OSError:
                        pass

            self._save_accounts_index()
            self._thread_local = threading.local()

    def is_connected(self, email: str = "") -> bool:
        return self._ensure_valid_creds(email) is not None

    def import_credentials_file(self, source_path: str) -> None:
        src = Path(source_path)
        if not src.exists():
            raise FileNotFoundError(f"Không tìm thấy file: {source_path}")
        shutil.copy2(src, self.credentials_path)

    def connect_oauth(self) -> dict[str, str]:
        """Run interactive browser OAuth2 login flow and add/activate that Google account."""
        if not self.credentials_path.exists():
            raise FileNotFoundError(
                "Chưa có file credentials.json. Hãy chọn file credentials.json trong mục Tuỳ chọn."
            )
        flow = InstalledAppFlow.from_client_secrets_file(str(self.credentials_path), SCOPES)
        try:
            creds = cast(
                Credentials,
                flow.run_local_server(
                    port=0,
                    open_browser=True,
                    timeout_seconds=OAUTH_LOCAL_SERVER_TIMEOUT_SEC,
                ),
            )
        except WSGITimeoutError as exc:
            raise TimeoutError(
                f"Quá thời gian chờ đăng nhập Google ({OAUTH_LOCAL_SERVER_TIMEOUT_SEC}s). Vui lòng thử lại."
            ) from exc
        email = ""
        name = ""
        try:
            svc = build("drive", "v3", credentials=creds, cache_discovery=False)
            about = svc.about().get(fields="user(displayName,emailAddress)").execute()
            user = about.get("user", {})
            email = str(user.get("emailAddress") or "").strip().lower()
            name = str(user.get("displayName") or "")
        except Exception as exc:
            raise RuntimeError(
                "Không thể lấy thông tin tài khoản Google sau khi đăng nhập. Vui lòng thử lại."
            ) from exc
        if not email:
            raise RuntimeError(
                "Không thể xác định email tài khoản Google sau khi đăng nhập. Vui lòng thử lại."
            )
        with self._lock:
            self._creds = creds
            self._revoked_accounts.discard(email)
            self._active_email = email
            self._account_creds[email] = creds
            self._account_profiles[email] = {"email": email, "name": name}
            if email not in self._account_order:
                self._account_order.append(email)
            self._save_token(creds, email=email)
            self._save_accounts_index()
            self._thread_local = threading.local()
        return {
            "connected": "true",
            "email": email,
            "name": name,
        }

    def list_accounts(self) -> list[dict[str, Any]]:
        self._ensure_active_indexed()
        with self._lock:
            out: list[dict[str, Any]] = []
            for em in self._account_order:
                prof = self._account_profiles.get(em, {"email": em, "name": ""})
                out.append(
                    {
                        "email": em,
                        "name": prof.get("name", ""),
                        "active": em == self._active_email,
                    }
                )
            return out

    def switch_account(self, email: str) -> dict[str, str]:
        target = (email or "").strip().lower()
        if not target:
            raise ValueError("Thiếu địa chỉ email tài khoản cần chuyển.")
        needs_refresh = False
        with self._lock:
            creds = self._account_creds.get(target)
            if creds is None and target in self._account_profiles and target not in self._revoked_accounts:
                tp = self._account_token_path(target, for_read=True)
                if tp.exists():
                    creds = self._load_creds_file(tp, persist_email=target, allow_refresh=False)
                    if creds is not None:
                        self._account_creds[target] = creds
            if creds is None:
                raise RuntimeError(f"Tài khoản '{target}' chưa đăng nhập hoặc đã hết hạn.")
            if creds.expired and creds.refresh_token:
                needs_refresh = True
        if needs_refresh:
            creds = self._ensure_valid_creds(target)
            if creds is None:
                raise RuntimeError(f"Tài khoản '{target}' chưa đăng nhập hoặc đã hết hạn.")
        with self._lock:
            self._active_email = target
            self._creds = creds
            if target not in self._account_order:
                self._account_order.append(target)
            self._save_token(creds, email=target)
            self._save_accounts_index()
            self._thread_local = threading.local()
        return self.get_account_info()

    def remove_account(self, email: str = "") -> dict[str, Any]:
        with self._lock:
            target = (email or self._active_email or "").strip().lower()
            if not target:
                self._creds = None
                self._active_email = ""
                self._thread_local = threading.local()
                if self.token_path.exists():
                    self.token_path.unlink(missing_ok=True)
                return {"accounts": [], "active": {"connected": "false", "email": "", "name": ""}}

            self._account_creds.pop(target, None)
            self._account_profiles.pop(target, None)
            self._last_refresh_ts.pop(target, None)
            self._revoked_accounts.discard(target)
            if target in self._account_order:
                self._account_order.remove(target)
            try:
                self._unlink_account_tokens_locked(target)
            except Exception:
                pass

            if target == self._active_email:
                if self._account_order:
                    nxt = self._account_order[0]
                    self._active_email = nxt
                    self._creds = self._account_creds.get(nxt)
                    if self._creds is not None:
                        self._save_token(self._creds, email=nxt)
                else:
                    self._active_email = ""
                    self._creds = None
                    if self.token_path.exists():
                        self.token_path.unlink(missing_ok=True)
            self._save_accounts_index()
            self._thread_local = threading.local()

        return {
            "accounts": self.list_accounts(),
            "active": self.get_account_info(),
        }

    def disconnect(self, email: Optional[str] = None) -> None:
        self.remove_account(email or "")

    def get_access_token(self) -> Optional[str]:
        creds = self._ensure_valid_creds("")
        return creds.token if creds and creds.valid else None

    def get_access_token_for_account(self, email: str = "") -> Optional[str]:
        target = (email or "").strip().lower()
        creds = self._ensure_valid_creds(target)
        return creds.token if creds and creds.valid else None

    def force_refresh_token(self, email: str = "") -> Optional[str]:
        """Force-refresh OAuth access token after HTTP 401 (deduplicated per-account outside global lock)."""
        with self._lock:
            target = (email or self._active_email or "").strip().lower()
            if not target or target == self._active_email:
                creds = self._creds
                target = self._active_email
            else:
                creds = self._account_creds.get(target)
                if (
                    creds is None
                    and target
                    and target in self._account_profiles
                    and target not in self._revoked_accounts
                ):
                    tp = self._account_token_path(target, for_read=True)
                    if tp.exists():
                        creds = self._load_creds_file(tp, persist_email=target, allow_refresh=False)
                        if creds is not None:
                            self._account_creds[target] = creds
            if not creds or not creds.refresh_token:
                return None
            key = target or "__active__"

        acct_lock = self._get_account_refresh_lock(key)
        with acct_lock:
            with self._lock:
                if not target or target == self._active_email:
                    creds = self._creds
                else:
                    creds = self._account_creds.get(target)
                if not creds or not creds.refresh_token:
                    return None
                now = time.monotonic()
                if now - self._last_refresh_ts.get(key, -math.inf) < 5.0:
                    return creds.token if creds.valid else None

            try:
                creds.refresh(Request())
            except Exception as exc:
                if _is_invalid_grant_error(exc):
                    self._quarantine_revoked(target)
                return None

            with self._lock:
                still_registered = (
                    (not target and self._creds is creds)
                    or (
                        bool(target)
                        and (
                            self._account_creds.get(target) is creds
                            or (target == self._active_email and self._creds is creds)
                        )
                    )
                )
                if not still_registered:
                    return None
                self._save_token(creds, email=target)
                self._last_refresh_ts[key] = time.monotonic()
                self._thread_local = threading.local()
            return creds.token if creds.valid else None

    def get_service(self, api_key: str = ""):
        """Return a thread-local Google Drive API v3 service instance for active account (or API key)."""
        creds = self._ensure_valid_creds("")
        if creds is not None:
            active_email = self.get_active_email()
            svc = getattr(self._thread_local, "oauth_service", None)
            svc_email = getattr(self._thread_local, "oauth_email", None)
            if svc is None or svc_email != active_email:
                svc = build("drive", "v3", credentials=creds, cache_discovery=False)
                self._thread_local.oauth_service = svc
                self._thread_local.oauth_email = active_email
            return svc
        if api_key:
            svc = getattr(self._thread_local, "apikey_service", None)
            if svc is None or getattr(self._thread_local, "apikey_val", None) != api_key:
                svc = build("drive", "v3", developerKey=api_key, cache_discovery=False)
                self._thread_local.apikey_service = svc
                self._thread_local.apikey_val = api_key
            return svc
        return None

    def get_service_for_account(self, account_email: str = "", api_key: str = ""):
        """Return a thread-local Google Drive API v3 service for a specific connected email."""
        target = (account_email or "").strip().lower()
        if not target:
            return self.get_service(api_key=api_key)
        creds = self._ensure_valid_creds(target)
        if creds is None:
            return None
        svc_map = getattr(self._thread_local, "account_services", None)
        if svc_map is None:
            svc_map = {}
            self._thread_local.account_services = svc_map
        svc = svc_map.get(target)
        if svc is None:
            svc = build("drive", "v3", credentials=creds, cache_discovery=False)
            svc_map[target] = svc
        return svc

    def get_account_info(self) -> dict[str, str]:
        if not self.is_connected():
            return {"connected": "false", "email": "", "name": ""}
        with self._lock:
            if self._active_email and self._active_email in self._account_profiles:
                prof = self._account_profiles[self._active_email]
                if prof.get("email"):
                    return {
                        "connected": "true",
                        "email": prof["email"],
                        "name": prof.get("name", ""),
                    }
        try:
            svc = self.get_service()
            if svc is None:
                return {"connected": "false", "email": "", "name": ""}
            about = svc.about().get(fields="user(displayName,emailAddress)").execute()
            user = about.get("user", {})
            email = str(user.get("emailAddress", "")).strip().lower()
            name = str(user.get("displayName", ""))
            if email:
                with self._lock:
                    self._active_email = email
                    if self._creds is not None:
                        self._account_creds[email] = self._creds
                        self._account_profiles[email] = {"email": email, "name": name}
                        if email not in self._account_order:
                            self._account_order.insert(0, email)
                        self._save_token(self._creds, email=email)
                        self._save_accounts_index()
            return {
                "connected": "true",
                "email": email,
                "name": name,
            }
        except Exception:
            return {"connected": "true", "email": self._active_email, "name": ""}
