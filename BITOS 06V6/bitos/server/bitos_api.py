"""BITOS API — the single server-side API for BIP applications and extensions.

The API deliberately contains no UI API: it does not expose Tk widgets, windows,
canvas objects, UI callbacks, wallpaper rendering, or arbitrary attribute access.
All process-facing operations are allow-listed, app-scoped, permission checked,
loopback-only, and audited.
"""
from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import socketserver
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable


class BITOSAPIError(RuntimeError):
    """Invalid, unavailable, or denied BITOS API operation."""


_APP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_EVENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}$")
_WINDOWS_RESERVED_NAMES = frozenset({"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))})
_ALLOWED_SOUNDS = frozenset({
    "startup", "logon", "login", "logoff", "shutdown", "error",
    "notification", "success", "succes", "warning", "usb_connect",
    "usb_disconnect", "click",
})
_MAX_REQUEST = 3 * 1024 * 1024
_MAX_RESPONSE = 3 * 1024 * 1024
_MAX_TEXT = 2 * 1024 * 1024
_MAX_JSON = 1024 * 1024


class _BIPRequestHandler(socketserver.StreamRequestHandler):
    """One bounded request per short-lived loopback connection."""

    def setup(self):
        super().setup()
        self.request.settimeout(5.0)

    def handle(self):
        response: dict[str, Any]
        try:
            raw = self.rfile.readline(_MAX_REQUEST + 1)
            if not raw:
                return
            if len(raw) > _MAX_REQUEST or not raw.endswith(b"\n"):
                raise BITOSAPIError("Request is too large or is not newline-terminated")
            request = json.loads(raw.decode("utf-8"))
            result = self.server.api._handle_transport_request(  # type: ignore[attr-defined]
                self.server.app_id, self.server.token, request  # type: ignore[attr-defined]
            )
            response = {"ok": True, "result": result}
        except Exception as exc:
            # Keep protocol errors useful while avoiding stack traces or host paths.
            message = str(exc).replace("\x00", " ")[:300] or "BITOS API request failed"
            response = {"ok": False, "error": message}
        try:
            payload = json.dumps(response, ensure_ascii=False, default=str).encode("utf-8") + b"\n"
            if len(payload) > _MAX_RESPONSE:
                payload = b'{"ok":false,"error":"BITOS API response exceeds 3 MiB"}\n'
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


class _BIPAPIServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    block_on_close = False
    request_queue_size = 16


class _SoundService:
    def __init__(self, bitos, context=None):
        self._bitos = bitos
        self._context = context

    def play(self, name: str) -> bool:
        if self._context is not None:
            self._context._ensure_open()
        name = str(name).lower()
        if name not in _ALLOWED_SOUNDS:
            raise BITOSAPIError("Unknown system sound")
        return bool(self._bitos.sound_manager.play(name))


class _MonitorService:
    def __init__(self, context=None):
        self._context = context

    def snapshot(self) -> dict[str, Any]:
        if self._context is not None:
            self._context._ensure_open()
        # Read-only, one-shot data collection. It does not schedule UI work.
        try:
            from bitos.server.monitor import SystemMonitor
            return SystemMonitor._collect_state()
        except Exception as exc:
            raise BITOSAPIError("System monitor is unavailable") from exc


class _SecurityService:
    def __init__(self, api, app_id, context=None):
        self._api, self._app_id, self._context = api, app_id, context

    def audit(self, action: str, details: Any = None) -> None:
        if self._context is not None:
            self._context._ensure_open()
        if self._api._closed:
            raise BITOSAPIError("BITOS API is shutting down")
        self._api._audit(self._app_id, "system.audit", str(action), "recorded", details)


class _TaskService:
    """Narrow server-side facade over BITOS' background worker pool."""

    def __init__(self, bitos, context=None):
        self._bitos = bitos
        self._context = context

    @property
    def active_count(self) -> int:
        if self._context is not None:
            self._context._ensure_open()
        manager = getattr(self._bitos, "task_manager", None)
        return int(getattr(manager, "active_count", 0)) if manager else 0

    def submit(self, function: Callable[..., Any], *args: Any, automatic: bool = False, **kwargs: Any):
        if self._context is not None:
            self._context._ensure_open()
        manager = getattr(self._bitos, "task_manager", None)
        if manager is None or not callable(function):
            raise BITOSAPIError("Background task service is unavailable")
        # UI callbacks are deliberately not accepted through the server API.
        if "on_success" in kwargs or "on_error" in kwargs:
            raise BITOSAPIError("UI callbacks are not part of BITOS API")
        return manager.submit(function, *args, automatic=automatic, **kwargs)


class BITOSServerAPI:
    """Per-app server API context; no UI objects or unrestricted service handles."""

    API_VERSION = "1.1"

    def __init__(self, api: "BITOSAPI", app_id: str):
        api._validate_app_id(app_id)
        self._api = api
        self.extension_id = app_id
        self.data_dir = api._app_data_dir(app_id)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._timers: set[threading.Timer] = set()
        self._closed = False
        self._timer_lock = threading.RLock()

    def _ensure_open(self) -> None:
        if self._closed or self._api._closed:
            raise BITOSAPIError("BITOS API context is closed")

    @property
    def version(self) -> str:
        return str(getattr(self._api.bitos, "version", "unknown"))

    @property
    def user(self) -> str:
        return str(getattr(self._api.bitos, "current_user", "User"))

    @property
    def system_paths(self) -> dict[str, str]:
        return self._api.public_system_paths()

    def log(self, message: Any) -> None:
        self._ensure_open()
        self._api._audit(self.extension_id, "system.log", "app_log", "recorded", {"message": str(message)[:2000]})

    def emit(self, event: str, **payload: Any) -> int:
        self._ensure_open()
        return self._api.emit(self.extension_id, event, payload)

    def on(self, event: str, callback: Callable[..., Any]) -> Callable[[], None]:
        self._ensure_open()
        return self._api.on(self.extension_id, event, callback)

    def schedule(self, milliseconds: int, callback: Callable[[], Any]) -> threading.Timer:
        """Schedule server-side work; never schedules callbacks on the UI thread."""
        self._ensure_open()
        if isinstance(milliseconds, bool) or not isinstance(milliseconds, int) or not 0 <= milliseconds <= 86_400_000:
            raise BITOSAPIError("Delay must be an integer from 0 to 86400000 milliseconds")
        if not callable(callback):
            raise BITOSAPIError("Scheduled task must be callable")

        def run():
            try:
                if not self._closed:
                    callback()
            except Exception as exc:
                if not self._closed:
                    try:
                        self.log(f"Scheduled task failed: {exc}")
                    except Exception:
                        pass
            finally:
                with self._timer_lock:
                    self._timers.discard(timer)

        timer = threading.Timer(milliseconds / 1000.0, run)
        timer.daemon = True
        with self._timer_lock:
            self._timers.add(timer)
        timer.start()
        return timer

    def call_later(self, milliseconds: int, callback: Callable[[], Any]) -> threading.Timer:
        """Compatibility name for server-side scheduling; never enters the UI loop."""
        return self.schedule(milliseconds, callback)

    def read_data(self, name: str, default: Any = None) -> Any:
        self._ensure_open()
        path = self._api._safe_relative_path(self.data_dir, name)
        try:
            if path.stat().st_size > _MAX_JSON:
                raise BITOSAPIError("App data file exceeds the 1 MiB limit")
            with path.open("r", encoding="utf-8") as stream:
                return json.load(stream)
        except FileNotFoundError:
            return default

    def write_data(self, name: str, value: Any) -> str:
        self._ensure_open()
        payload = json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")
        if len(payload) > _MAX_JSON:
            raise BITOSAPIError("App data exceeds the 1 MiB limit")
        path = self._api._safe_relative_path(self.data_dir, name)
        self._api._atomic_write(path, payload)
        return str(path)

    def audit(self, action: str, details: Any = None) -> None:
        self._ensure_open()
        _SecurityService(self._api, self.extension_id, self).audit(action, details)

    def get_service(self, name: str):
        self._ensure_open()
        name = str(name).lower()
        if name == "tasks":
            return _TaskService(self._api.bitos, self)
        if name == "sound":
            return _SoundService(self._api.bitos, self)
        if name == "monitor":
            return _MonitorService(self)
        if name == "security":
            return _SecurityService(self._api, self.extension_id, self)
        raise KeyError("Unknown or unavailable BITOS service: " + name)

    def get_path(self, name: str) -> str:
        self._ensure_open()
        paths = self.system_paths
        if name not in paths:
            raise KeyError("Path is not exposed by BITOS API: " + str(name))
        return paths[name]

    def close(self) -> None:
        self._closed = True
        with self._timer_lock:
            timers = list(self._timers)
            self._timers.clear()
        for timer in timers:
            timer.cancel()
        self._api.remove_listeners(self.extension_id)


class BITOSAPI:
    """Central BITOS server API and authenticated BIP process gateway."""

    API_VERSION = "1.1"
    POLICIES = frozenset({"allow", "deny", "ask"})
    CAPABILITIES = frozenset({
        "files.read", "files.write", "data.read", "data.write",
        "system.log", "system.audit", "service.sound", "service.monitor",
        "events.emit", "apps.list", "apps.launch", "system.diagnostics",
    })
    PROTECTED_CAPABILITIES = frozenset({
        "system.serial_number", "system.secrets", "system.security_settings",
        "system.protected_files", "system.kernel", "system.bootloader",
        "system.process.execute", "system.filesystem.unrestricted",
    })

    def __init__(self, bitos, permission_prompt: Callable | None = None):
        self.bitos = bitos
        self.root = Path(bitos.system_paths["root"]).resolve()
        self.apps_dir = Path(bitos.system_paths.get("apps", self.root / "Apps")).resolve()
        self.security_dir = Path(bitos.system_paths["security"]).resolve()
        self.logs_dir = Path(bitos.system_paths["logs"]).resolve()
        self.security_dir.mkdir(parents=True, exist_ok=True)
        self.settings_file = self.security_dir / "bitos_api_permissions.json"
        self.audit_file = self.logs_dir / "bitos_api.log"
        self.permission_prompt = permission_prompt
        self._lock = threading.RLock()
        self._transport_lock = threading.RLock()
        self._transports: dict[_BIPAPIServer, dict[str, Any]] = {}
        self._listeners: dict[str, list[tuple[str, Callable[..., Any]]]] = {}
        self._contexts: dict[str, BITOSServerAPI] = {}
        self._closed = False
        self._settings = self._load_settings()

    # ---- state and permissions -------------------------------------------------
    def _load_settings(self) -> dict[str, Any]:
        defaults: dict[str, Any] = {"enabled": True, "apps": {}}
        try:
            data = json.loads(self.settings_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return defaults
            defaults["enabled"] = data.get("enabled") is not False
            raw_apps = data.get("apps", {})
            if not isinstance(raw_apps, dict):
                return defaults
            for app_id, raw in raw_apps.items():
                try:
                    self._validate_app_id(app_id)
                except BITOSAPIError:
                    continue
                if not isinstance(raw, dict):
                    continue
                policies = raw.get("policies", {})
                if not isinstance(policies, dict):
                    policies = {}
                clean_policies = {
                    str(cap): str(policy)
                    for cap, policy in policies.items()
                    if cap in self.CAPABILITIES and policy in self.POLICIES
                }
                defaults["apps"][app_id] = {
                    "muted": raw.get("muted") is True,
                    "policies": clean_policies,
                    "request_count": max(0, self._safe_int(raw.get("request_count", 0))),
                    "denied_count": max(0, self._safe_int(raw.get("denied_count", 0))),
                    "capability_counts": raw.get("capability_counts", {}) if isinstance(raw.get("capability_counts"), dict) else {},
                }
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError):
            # Corrupt settings fail closed for stored permissions: fresh apps ask.
            pass
        return defaults

    @staticmethod
    def _safe_int(value: Any) -> int:
        try:
            if isinstance(value, bool):
                return 0
            return int(value)
        except (TypeError, ValueError, OverflowError):
            return 0

    def _save_settings(self) -> None:
        self.security_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self._settings, indent=2, ensure_ascii=False).encode("utf-8")
        self._atomic_write(self.settings_file, payload)

    def set_enabled(self, enabled: bool) -> None:
        if not isinstance(enabled, bool):
            raise BITOSAPIError("enabled must be a boolean")
        with self._lock:
            self._settings["enabled"] = enabled
            self._save_settings()
        self._audit("SYSTEM", "api.global", "set_enabled", "updated", {"enabled": enabled})

    def is_enabled(self) -> bool:
        with self._lock:
            return bool(self._settings.get("enabled", True)) and not self._closed

    def set_app_policy(self, app_id: str, capability: str, policy: str) -> None:
        self._validate_app_id(app_id)
        if capability not in self.CAPABILITIES:
            raise BITOSAPIError("Unknown or unsupported capability")
        if policy not in self.POLICIES:
            raise BITOSAPIError("Policy must be allow, deny, or ask")
        with self._lock:
            app = self._app_record(app_id)
            app["policies"][capability] = policy
            if policy == "ask":
                app["muted"] = False
            self._save_settings()
        self._audit(app_id, capability, "set_policy", "updated", {"policy": policy})

    def mute_app(self, app_id: str, muted: bool = True) -> None:
        self._validate_app_id(app_id)
        if not isinstance(muted, bool):
            raise BITOSAPIError("muted must be a boolean")
        with self._lock:
            self._app_record(app_id)["muted"] = muted
            self._save_settings()
        self._audit(app_id, "api.app", "mute_app", "updated", {"muted": muted})

    def get_app_policy(self, app_id: str, capability: str) -> str:
        self._validate_app_id(app_id)
        if capability not in self.CAPABILITIES:
            raise BITOSAPIError("Unknown or unsupported capability")
        with self._lock:
            return self._app_record(app_id)["policies"].get(capability, "ask")

    def get_app_ids(self) -> list[str]:
        with self._lock:
            return sorted(self._settings["apps"])

    def get_app_status(self, app_id: str) -> dict[str, Any]:
        self._validate_app_id(app_id)
        with self._lock:
            record = self._app_record(app_id)
            return {
                "muted": bool(record.get("muted")),
                "policies": dict(record.get("policies", {})),
                "request_count": self._safe_int(record.get("request_count")),
                "denied_count": self._safe_int(record.get("denied_count")),
            }

    def request(self, app_id: str, capability: str, action: str,
                details: Any = None, handler: Callable[[], Any] | None = None):
        self._validate_app_id(app_id)
        if capability not in self.CAPABILITIES:
            self._audit(app_id, capability, action, "invalid_capability", details)
            raise BITOSAPIError("Unsupported BITOS API capability")
        if capability in self.PROTECTED_CAPABILITIES:
            self._audit(app_id, capability, action, "system_protected", details)
            raise BITOSAPIError("This system capability is protected")
        if not self.is_enabled():
            self._audit(app_id, capability, action, "blocked_global_api_off", details)
            raise BITOSAPIError("BITOS API is globally disabled")

        with self._lock:
            app = self._app_record(app_id)
            app["request_count"] = self._safe_int(app.get("request_count")) + 1
            counts = app.setdefault("capability_counts", {})
            counts[capability] = self._safe_int(counts.get(capability)) + 1
            if app.get("muted"):
                app["denied_count"] = self._safe_int(app.get("denied_count")) + 1
                self._save_settings()
                denied = True
                policy = "deny"
                prompt_count = counts[capability]
            else:
                policy = app.get("policies", {}).get(capability, "ask")
                denied = policy == "deny"
                prompt_count = counts[capability]
                if denied:
                    app["denied_count"] = self._safe_int(app.get("denied_count")) + 1
                self._save_settings()

        if denied:
            self._audit(app_id, capability, action, "denied_by_policy", details)
            raise BITOSAPIError("Permission denied by BITOS API policy")

        if policy == "ask":
            if not callable(self.permission_prompt):
                self._audit(app_id, capability, action, "blocked_no_prompt_handler", details)
                raise BITOSAPIError("BITOS API permission prompt is unavailable; request denied")
            try:
                choice = self.permission_prompt(app_id, capability, action, self._safe_details(details), prompt_count)
            except Exception as exc:
                self._audit(app_id, capability, action, "permission_prompt_error", {"error": str(exc)[:500]})
                raise BITOSAPIError("BITOS API permission prompt failed; request denied") from exc
            if choice == "allow_always":
                self.set_app_policy(app_id, capability, "allow")
            elif choice == "mute":
                self.mute_app(app_id, True)
                self._audit(app_id, capability, action, "muted_by_user", details)
                raise BITOSAPIError("This BIP application has been muted")
            elif choice != "allow_once":
                with self._lock:
                    app = self._app_record(app_id)
                    app["denied_count"] = self._safe_int(app.get("denied_count")) + 1
                    self._save_settings()
                self._audit(app_id, capability, action, "denied_by_user", details)
                raise BITOSAPIError("Permission denied by user")

        try:
            result = handler() if handler is not None else True
        except Exception as exc:
            self._audit(app_id, capability, action, "operation_failed", {"error": str(exc)[:500]})
            if isinstance(exc, BITOSAPIError):
                raise
            raise BITOSAPIError("BITOS API operation failed") from exc
        self._audit(app_id, capability, action, "allowed", details)
        return result

    def _app_record(self, app_id: str) -> dict[str, Any]:
        apps = self._settings.setdefault("apps", {})
        return apps.setdefault(app_id, {
            "muted": False, "policies": {}, "request_count": 0,
            "denied_count": 0, "capability_counts": {},
        })

    # ---- audit -----------------------------------------------------------------
    @classmethod
    def _safe_details(cls, details: Any) -> dict[str, Any]:
        if not isinstance(details, dict):
            return {}
        sensitive = ("token", "password", "secret", "pin", "content", "credential", "authorization", "api_key")

        def clean_value(value: Any, depth: int = 0):
            if depth >= 3:
                return "[nested data omitted]"
            if isinstance(value, dict):
                result = {}
                for key, nested in list(value.items())[:16]:
                    name = str(key)[:80]
                    result[name] = "[redacted]" if any(word in name.casefold() for word in sensitive) else clean_value(nested, depth + 1)
                return result
            if isinstance(value, (list, tuple)):
                return [clean_value(item, depth + 1) for item in value[:16]]
            if isinstance(value, str):
                return value[:500]
            if isinstance(value, (int, float, bool)) or value is None:
                return value
            return str(value)[:300]

        clean: dict[str, Any] = {}
        for key, value in list(details.items())[:32]:
            name = str(key)[:80]
            clean[name] = "[redacted]" if any(word in name.casefold() for word in sensitive) else clean_value(value)
        return clean

    def _audit(self, app_id: str, capability: str, action: str, outcome: str, details: Any = None) -> None:
        record = {
            "time": datetime.now().astimezone().isoformat(timespec="seconds"),
            "request_id": uuid.uuid4().hex,
            "app_id": str(app_id)[:64],
            "capability": str(capability)[:96],
            "action": str(action)[:120],
            "outcome": str(outcome)[:80],
            "details": self._safe_details(details),
        }
        try:
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            with self.audit_file.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            pass
        security = getattr(self.bitos, "security", None)
        if security and hasattr(security, "log_security_event"):
            try:
                security.log_security_event("BITOS_API", json.dumps(record, ensure_ascii=False))
            except Exception:
                pass

    # ---- app and filesystem scoping -------------------------------------------
    @staticmethod
    def _validate_app_id(app_id: str) -> None:
        if not isinstance(app_id, str) or not _APP_ID_RE.fullmatch(app_id) or app_id in {".", ".."}:
            raise BITOSAPIError("Invalid BIP application ID")
        if app_id.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
            raise BITOSAPIError("BIP application ID is reserved by the filesystem")

    @staticmethod
    def _is_link_like(path: Path) -> bool:
        try:
            if path.is_symlink():
                return True
            is_junction = getattr(path, "is_junction", None)
            return bool(is_junction()) if callable(is_junction) else False
        except OSError:
            return True

    @classmethod
    def _reject_link_components(cls, base: Path, candidate: Path) -> None:
        """Reject symlinks/junctions from an allowed root through the target."""
        base_abs = Path(os.path.abspath(base))
        candidate_abs = Path(os.path.abspath(candidate))
        try:
            relative = candidate_abs.relative_to(base_abs)
        except ValueError as exc:
            raise BITOSAPIError("Path escapes its allowed directory") from exc
        current = base_abs
        if cls._is_link_like(current):
            raise BITOSAPIError("Symbolic-link application roots are not allowed")
        for part in relative.parts:
            current = current / part
            if cls._is_link_like(current):
                raise BITOSAPIError("Symbolic links and junctions are not allowed in application paths")

    def _app_root(self, app_id: str) -> Path:
        self._validate_app_id(app_id)
        allowed_roots = [self.apps_dir, self.apps_dir / "Mods"]
        mods_root = getattr(self.bitos, "system_paths", {}).get("mods")
        if mods_root:
            allowed_roots.append(Path(mods_root))
        allowed_roots.append(self.root / "mods")

        seen: set[str] = set()
        for allowed in allowed_roots:
            allowed = Path(os.path.abspath(allowed))
            identity = os.path.normcase(str(allowed))
            if identity in seen:
                continue
            seen.add(identity)
            candidate = allowed / app_id
            try:
                self._reject_link_components(allowed, candidate)
                if not candidate.is_dir():
                    continue
                allowed_real = allowed.resolve(strict=True)
                resolved = candidate.resolve(strict=True)
                resolved.relative_to(allowed_real)
                return resolved
            except FileNotFoundError:
                continue
            except ValueError:
                continue
        raise BITOSAPIError("BIP package directory is unavailable")

    def _app_data_dir(self, app_id: str) -> Path:
        root = self._app_root(app_id)
        data = self._safe_relative_path(root, "data")
        data.mkdir(parents=True, exist_ok=True)
        if not data.is_dir():
            raise BITOSAPIError("BIP data path is not a directory")
        return data

    @classmethod
    def _safe_relative_path(cls, root: Path, relative: Any) -> Path:
        if not isinstance(relative, str) or not relative or "\x00" in relative:
            raise BITOSAPIError("A non-empty relative path is required")
        normalized = relative.replace("\\", "/")
        if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
            raise BITOSAPIError("Absolute paths are not allowed")
        parts = normalized.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            raise BITOSAPIError("Invalid relative path")
        invalid_windows_chars = set('<>:\"|?*')
        for part in parts:
            if any(char in invalid_windows_chars for char in part) or part.endswith((".", " ")):
                raise BITOSAPIError("Path contains characters not supported on Windows")
            if part.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
                raise BITOSAPIError("Path contains a reserved Windows device name")
        root_abs = Path(os.path.abspath(root))
        candidate = root_abs.joinpath(*parts)
        cls._reject_link_components(root_abs, candidate)
        resolved_root = root_abs.resolve()
        resolved = candidate.resolve(strict=False)
        try:
            resolved.relative_to(resolved_root)
        except ValueError as exc:
            raise BITOSAPIError("Path escapes its allowed directory") from exc
        return resolved

    @staticmethod
    def _atomic_write(path: Path, payload: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + ".bitos-tmp-" + uuid.uuid4().hex)
        try:
            with temp.open("xb") as stream:
                stream.write(payload)
                stream.flush()
                try:
                    os.fsync(stream.fileno())
                except OSError:
                    pass
            os.replace(temp, path)
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass

    def _read_app_data(self, app_id: str, name: Any, default: Any = None) -> Any:
        data_dir = self._app_data_dir(app_id)
        path = self._safe_relative_path(data_dir, name)
        try:
            if path.stat().st_size > _MAX_JSON:
                raise BITOSAPIError("App data file exceeds the 1 MiB limit")
            with path.open("r", encoding="utf-8") as stream:
                return json.load(stream)
        except FileNotFoundError:
            return default

    def _write_app_data(self, app_id: str, name: Any, value: Any) -> str:
        payload = json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")
        if len(payload) > _MAX_JSON:
            raise BITOSAPIError("App data exceeds the 1 MiB limit")
        data_dir = self._app_data_dir(app_id)
        path = self._safe_relative_path(data_dir, name)
        self._atomic_write(path, payload)
        return str(path)

    def public_system_paths(self) -> dict[str, str]:
        paths = getattr(self.bitos, "system_paths", {})
        exposed = {}
        for name in ("apps", "config", "sounds"):
            value = paths.get(name)
            if value:
                exposed[name] = str(Path(value).resolve())
        return exposed

    # ---- in-process server API contexts and event bus -------------------------
    def bind_server(self, app_id: str) -> BITOSServerAPI:
        self._validate_app_id(app_id)
        with self._lock:
            if self._closed:
                raise BITOSAPIError("BITOS API is shutting down")
            self._app_root(app_id)
            context = self._contexts.get(app_id)
            if context is not None:
                return context
            context = BITOSServerAPI(self, app_id)
            self._contexts[app_id] = context
            return context

    def on(self, owner_id: str, event: str, callback: Callable[..., Any]) -> Callable[[], None]:
        self._validate_app_id(owner_id)
        if not isinstance(event, str) or not _EVENT_RE.fullmatch(event):
            raise BITOSAPIError("Invalid event name")
        if not callable(callback):
            raise BITOSAPIError("Event callback must be callable")
        entry = (owner_id, callback)
        with self._lock:
            self._listeners.setdefault(event, []).append(entry)

        def unsubscribe():
            with self._lock:
                listeners = self._listeners.get(event, [])
                if entry in listeners:
                    listeners.remove(entry)
                if not listeners:
                    self._listeners.pop(event, None)
        return unsubscribe

    def emit(self, owner_id: str, event: str, payload: dict[str, Any]) -> int:
        self._validate_app_id(owner_id)
        if not isinstance(event, str) or not _EVENT_RE.fullmatch(event):
            raise BITOSAPIError("Invalid event name")
        if not isinstance(payload, dict):
            raise BITOSAPIError("Event payload must be an object")
        try:
            encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise BITOSAPIError("Event payload must contain JSON-compatible values") from exc
        if len(encoded) > 16 * 1024:
            raise BITOSAPIError("Event payload exceeds 16 KiB")
        with self._lock:
            listeners = list(self._listeners.get(event, []))
        delivered = 0
        for _subscriber, callback in listeners:
            try:
                callback(**payload)
                delivered += 1
            except Exception as exc:
                self._audit(owner_id, "events.emit", event, "listener_failed", {"error": str(exc)[:300]})
        self._audit(owner_id, "events.emit", event, "emitted", {"listeners": delivered})
        return delivered

    def remove_listeners(self, owner_id: str) -> None:
        with self._lock:
            for event in list(self._listeners):
                self._listeners[event] = [entry for entry in self._listeners[event] if entry[0] != owner_id]
                if not self._listeners[event]:
                    self._listeners.pop(event, None)
            context = self._contexts.get(owner_id)
            if context is not None and context._closed:
                self._contexts.pop(owner_id, None)

    # ---- authenticated local process transport --------------------------------
    def create_app_transport(self, app_id: str) -> dict[str, Any]:
        self._app_root(app_id)  # Only installed package directories can receive a token.
        if not self.is_enabled():
            raise BITOSAPIError("BITOS API is globally disabled")
        token = secrets.token_urlsafe(32)
        with self._transport_lock:
            if self._closed:
                raise BITOSAPIError("BITOS API is shutting down")
            server = _BIPAPIServer(("127.0.0.1", 0), _BIPRequestHandler)
            server.api = self
            server.app_id = app_id
            server.token = token
            thread = threading.Thread(
                target=server.serve_forever,
                name=f"BITOS-API-{app_id}",
                daemon=True,
            )
            self._transports[server] = {
                "server": server, "thread": thread, "app_id": app_id,
                "token": token, "created": time.monotonic(),
            }
            try:
                thread.start()
            except Exception:
                self._transports.pop(server, None)
                server.server_close()
                raise
        return {
            "host": "127.0.0.1", "port": server.server_address[1],
            "token": token, "app_id": app_id, "api_version": self.API_VERSION,
        }

    def register_process(self, app_id: str, process: Any, token: str | None = None) -> None:
        """Stop only this process' endpoint when that process exits."""
        self._validate_app_id(app_id)

        def monitor():
            try:
                process.wait()
            except Exception:
                pass
            finally:
                if token:
                    self.stop_transport_for_token(app_id, token)
                else:
                    self.stop_transport_for_app(app_id)

        thread = threading.Thread(target=monitor, name=f"BITOS-API-watch-{app_id}", daemon=True)
        thread.start()

    def stop_transport_for_token(self, app_id: str, token: str) -> None:
        with self._transport_lock:
            entries = [(server, item) for server, item in self._transports.items()
                       if item.get("app_id") == app_id and hmac.compare_digest(str(item.get("token", "")), str(token))]
            for server, _item in entries:
                self._transports.pop(server, None)
        for server, _item in entries:
            self._stop_server(server)

    def stop_transport_for_app(self, app_id: str) -> None:
        with self._transport_lock:
            entries = [(server, item) for server, item in self._transports.items()
                       if item.get("app_id") == app_id]
            for server, _item in entries:
                self._transports.pop(server, None)
        for server, _item in entries:
            self._stop_server(server)

    def stop_transport(self) -> None:
        with self._transport_lock:
            entries = list(self._transports.items())
            self._transports.clear()
        for server, _item in entries:
            self._stop_server(server)

    @staticmethod
    def _stop_server(server: _BIPAPIServer) -> None:
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass

    def _handle_transport_request(self, app_id: str, expected_token: str, request: Any):
        self._validate_app_id(app_id)
        if not isinstance(request, dict):
            raise BITOSAPIError("Malformed API request")
        supplied = request.get("token")
        if not isinstance(supplied, str) or len(supplied) > 256 or not hmac.compare_digest(supplied, expected_token):
            self._audit(app_id, "api.session", "authenticate", "invalid_token")
            raise BITOSAPIError("Invalid BITOS API session token")
        with self._transport_lock:
            token_is_bound = any(
                item.get("app_id") == app_id and hmac.compare_digest(str(item.get("token", "")), expected_token)
                for item in self._transports.values()
            )
        if not token_is_bound:
            self._audit(app_id, "api.session", "authenticate", "unbound_token")
            raise BITOSAPIError("BITOS API session is not active for this application")
        if not self.is_enabled():
            raise BITOSAPIError("BITOS API is globally disabled")
        method = request.get("method")
        params = request.get("params", {})
        if not isinstance(method, str) or not isinstance(params, dict):
            raise BITOSAPIError("Malformed API method or parameters")

        if method == "system.info":
            return {
                "name": "BITOS", "version": str(getattr(self.bitos, "version", "unknown")),
                "build": str(getattr(self.bitos, "build", "unknown")),
                "api_version": self.API_VERSION, "app_id": app_id,
            }

        if method == "system.diagnostics":
            def run_diagnostics():
                checks = []
                def check(name, operation):
                    try:
                        detail = operation()
                        checks.append({"name": name, "ok": True, "details": str(detail)[:180]})
                    except Exception as exc:
                        checks.append({"name": name, "ok": False, "details": str(exc)[:180]})
                paths = getattr(self.bitos, "system_paths", {})
                for key in ("root", "config", "security", "logs", "temp", "desktop_files", "apps", "sounds"):
                    check("Папка системы: " + key,
                          lambda key=key: "доступна" if Path(paths[key]).is_dir()
                          else (_ for _ in ()).throw(BITOSAPIError("Каталог отсутствует")))
                ui = getattr(self.bitos, "ui_manager", None)
                check("UI: размеры и шрифты", lambda: "готово" if ui and isinstance(ui.get_sizes(), dict)
                      and isinstance(ui.get_fonts(), dict) else (_ for _ in ()).throw(BITOSAPIError("UI недоступен")))
                check("UI: цветовая схема", lambda: "готово" if ui and isinstance(ui.get_colors(), dict)
                      else (_ for _ in ()).throw(BITOSAPIError("Цветовая схема недоступна")))
                security = getattr(self.bitos, "security", None)
                check("Служба безопасности", lambda: "готово" if security and
                      isinstance(security.get_session_summary(), dict)
                      else (_ for _ in ()).throw(BITOSAPIError("SecurityManager недоступен")))
                errors = getattr(self.bitos, "error_manager", None)
                check("Журнал ошибок", lambda: "готово" if errors and
                      isinstance(errors.get_statistics(), dict)
                      else (_ for _ in ()).throw(BITOSAPIError("ErrorManager недоступен")))
                tasks = getattr(self.bitos, "task_manager", None)
                check("Фоновые задачи", lambda: "готово" if tasks and callable(getattr(tasks, "submit", None))
                      else (_ for _ in ()).throw(BITOSAPIError("Пул задач недоступен")))
                check("Серверный BITOS API", lambda: "включён" if self.is_enabled()
                      else (_ for _ in ()).throw(BITOSAPIError("API отключён")))
                def inspect_apps():
                    from bitos.server.updates import BipInstaller
                    installer = BipInstaller(None, self.bitos)
                    total, broken = 0, 0
                    for target_id, info in installer.installed_apps.items():
                        total += 1
                        try:
                            self._validate_app_id(target_id)
                            app_root = self._app_root(target_id)
                            main_name = str(info.get("main") or "main.pyw").replace("\\", "/")
                            main_file = self._safe_relative_path(app_root, main_name)
                            if not main_file.is_file():
                                broken += 1
                            elif main_file.suffix.lower() in {".py", ".pyw"}:
                                try:
                                    compile(main_file.read_bytes(), str(main_file), "exec")
                                except (SyntaxError, UnicodeError, OSError):
                                    broken += 1
                        except Exception:
                            broken += 1
                    if broken:
                        raise BITOSAPIError(f"приложений: {total}, повреждено: {broken}")
                    return f"приложений проверено: {total}, ошибок: 0"
                check("BIP: целостность установленных приложений", inspect_apps)
                def inspect_updater():
                    from bitos.server.updates import UpdateManager
                    if not UpdateManager._is_managed_path("bitos/server/core.py"):
                        raise BITOSAPIError("путь обновления ядра не разрешён")
                    if UpdateManager._is_managed_path("BETA 06V6/bitos/server/core.py"):
                        raise BITOSAPIError("обновлятор может затронуть старую версию")
                    return "область обновления ограничена BITOS 06V6"
                check("Обновлятор: границы 06V6", inspect_updater)
                good = sum(1 for item in checks if item["ok"])
                return {"checks": checks, "passed": good, "failed": len(checks) - good}
            return self.request(app_id, "system.diagnostics", "system.diagnostics", {}, run_diagnostics)

        if method == "apps.list":
            def list_apps():
                from bitos.server.updates import BipInstaller
                installer = BipInstaller(None, self.bitos)
                return [
                    {"id": app_id_value, "name": str(info.get("name", app_id_value)),
                     "version": str(info.get("version", "unknown")),
                     "icon": str(info.get("icon", "📦"))}
                    for app_id_value, info in sorted(installer.installed_apps.items())
                    if isinstance(info, dict)
                ]
            return self.request(app_id, "apps.list", "apps.list", {}, list_apps)

        if method == "apps.launch":
            target_app = params.get("app_id")
            self._validate_app_id(target_app)
            if target_app == app_id:
                raise BITOSAPIError("An app cannot launch itself through the diagnostic API")
            def launch_app():
                from bitos.server.updates import BipInstaller
                ok, message = BipInstaller(None, self.bitos).launch_app(target_app)
                if not ok:
                    raise BITOSAPIError(str(message))
                return {"launched": True, "app_id": target_app, "message": str(message)}
            return self.request(app_id, "apps.launch", "apps.launch", {"app_id": target_app}, launch_app)

        if method in {"files.read", "files.write"}:
            app_root = self._app_root(app_id)
            target = self._safe_relative_path(app_root, params.get("path"))
            if method == "files.read":
                def read_file():
                    if not target.is_file():
                        raise BITOSAPIError("Requested application file does not exist")
                    if target.stat().st_size > _MAX_TEXT:
                        raise BITOSAPIError("File exceeds the 2 MiB limit")
                    return target.read_text(encoding="utf-8")
                return self.request(app_id, "files.read", "files.read", {"path": params.get("path")}, read_file)
            content = params.get("content")
            if not isinstance(content, str) or len(content.encode("utf-8")) > _MAX_TEXT:
                raise BITOSAPIError("File content must be text no larger than 2 MiB")
            return self.request(
                app_id, "files.write", "files.write", {"path": params.get("path"), "content": "[redacted]"},
                lambda: self._write_app_file(target, content),
            )

        if method == "data.read":
            key = params.get("key")
            return self.request(app_id, "data.read", "data.read", {"key": key},
                                lambda: self._read_app_data(app_id, key, params.get("default")))
        if method == "data.write":
            key, value = params.get("key"), params.get("value")
            return self.request(app_id, "data.write", "data.write", {"key": key},
                                lambda: self._write_app_data(app_id, key, value))
        if method == "system.log":
            message = params.get("message")
            if not isinstance(message, str) or len(message) > 2000:
                raise BITOSAPIError("Log message must be text of at most 2000 characters")
            return self.request(app_id, "system.log", "system.log", {},
                                lambda: self._audit(app_id, "system.log", "app_log", "recorded", {"message": message}))
        if method == "system.audit":
            action = params.get("action")
            if not isinstance(action, str) or not action or len(action) > 120:
                raise BITOSAPIError("Audit action must be a non-empty string of at most 120 characters")
            return self.request(app_id, "system.audit", "system.audit", {},
                                lambda: self._audit(app_id, "system.audit", action, "recorded", params.get("details")))
        if method == "service.sound.play":
            name = params.get("name")
            if not isinstance(name, str) or name.lower() not in _ALLOWED_SOUNDS:
                raise BITOSAPIError("Unknown system sound")
            return self.request(app_id, "service.sound", "sound.play", {"name": name},
                                lambda: bool(self.bitos.sound_manager.play(name)))
        if method == "service.monitor.snapshot":
            return self.request(app_id, "service.monitor", "monitor.snapshot", {},
                                lambda: _MonitorService().snapshot())
        if method == "events.emit":
            event, payload = params.get("event"), params.get("payload", {})
            return self.request(app_id, "events.emit", "events.emit", {"event": event},
                                lambda: self.emit(app_id, event, payload))
        raise BITOSAPIError("Unsupported BITOS API method")

    @staticmethod
    def _write_app_file(target: Path, content: str) -> dict[str, Any]:
        BITOSAPI._atomic_write(target, content.encode("utf-8"))
        return {"written": True, "bytes": len(content.encode("utf-8"))}

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            contexts = list(self._contexts.values())
        for context in contexts:
            context.close()
        self.stop_transport()


# Stable import compatibility for projects that used `from bitos.server.API ...`.
__all__ = ["BITOSAPI", "BITOSAPIError", "BITOSServerAPI"]
