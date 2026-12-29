"""Public SDK for BIP applications talking to the BITOS server API.

Example::

    from bitos.server.bip_api_client import bitos
    info = bitos.system.info()
    settings = bitos.data.read("settings.json", {})
"""
from __future__ import annotations

import json
import os
import socket
from typing import Any


class BIPAPIError(RuntimeError):
    """Raised when the BITOS API is unavailable or rejects a call."""


class BIPAPIClient:
    MAX_REQUEST = 3 * 1024 * 1024
    MAX_RESPONSE = 3 * 1024 * 1024

    def __init__(self, timeout: float = 5.0):
        self.app_id = os.environ.get("BITOS_BIP_APP_ID", "")
        self.host = os.environ.get("BITOS_API_HOST", "127.0.0.1")
        try:
            self.port = int(os.environ.get("BITOS_API_PORT", "0") or 0)
        except ValueError:
            self.port = 0
        self.token = os.environ.get("BITOS_API_TOKEN", "")
        self.api_version = os.environ.get("BITOS_API_VERSION", "")
        self.timeout = max(0.1, min(float(timeout), 30.0))

    @property
    def available(self) -> bool:
        return bool(
            self.app_id and self.port and 1 <= self.port <= 65535
            and self.token and self.host == "127.0.0.1"
            and os.environ.get("BITOS_API_DISABLED") != "1"
        )

    def call(self, method: str, **params: Any):
        if not self.available:
            raise BIPAPIError("BITOS API unavailable; launch this app from BITOS")
        try:
            payload = json.dumps(
                {"token": self.token, "method": str(method), "params": params},
                ensure_ascii=False,
            ).encode("utf-8") + b"\n"
        except (TypeError, ValueError) as exc:
            raise BIPAPIError("BITOS API parameters must be JSON-compatible") from exc
        if len(payload) > self.MAX_REQUEST:
            raise BIPAPIError("BITOS API request exceeds 3 MiB")
        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
                sock.settimeout(self.timeout)
                sock.sendall(payload)
                chunks = bytearray()
                while b"\n" not in chunks:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    chunks.extend(chunk)
                    if len(chunks) > self.MAX_RESPONSE:
                        raise BIPAPIError("BITOS API response exceeds 3 MiB")
                if not chunks.endswith(b"\n"):
                    raise BIPAPIError("BITOS API returned an incomplete response")
            line = bytes(chunks).split(b"\n", 1)[0]
            response = json.loads(line.decode("utf-8"))
        except BIPAPIError:
            raise
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
            raise BIPAPIError(f"BITOS API transport error: {exc}") from exc
        if not isinstance(response, dict) or response.get("ok") is not True:
            message = response.get("error", "BITOS API request failed") if isinstance(response, dict) else "Invalid BITOS API response"
            raise BIPAPIError(str(message))
        return response.get("result")

    def system_info(self):
        return self.call("system.info")

    def file_read(self, path: str):
        return self.call("files.read", path=path)

    def file_write(self, path: str, content: str):
        return self.call("files.write", path=path, content=content)

    def data_read(self, key: str, default=None):
        return self.call("data.read", key=key, default=default)

    def data_write(self, key: str, value):
        return self.call("data.write", key=key, value=value)

    def log(self, message: str):
        return self.call("system.log", message=message)

    def audit(self, action: str, details=None):
        return self.call("system.audit", action=action, details=details)

    def play_sound(self, name: str):
        return self.call("service.sound.play", name=name)

    def monitor_snapshot(self):
        return self.call("service.monitor.snapshot")

    def emit(self, event: str, **payload):
        return self.call("events.emit", event=event, payload=payload)

    def system_diagnostics(self):
        return self.call("system.diagnostics")

    def apps_list(self):
        return self.call("apps.list")

    def apps_launch(self, app_id: str):
        return self.call("apps.launch", app_id=str(app_id))


api = BIPAPIClient()


class _SystemAPI:
    def __init__(self, client):
        self.client = client
    def info(self):
        return self.client.system_info()
    def log(self, message):
        return self.client.log(message)
    def audit(self, action, details=None):
        return self.client.audit(action, details)
    def diagnostics(self):
        return self.client.system_diagnostics()


class _FilesAPI:
    def __init__(self, client):
        self.client = client
    def read(self, path):
        return self.client.file_read(path)
    def write(self, path, content):
        return self.client.file_write(path, content)


class _DataAPI:
    def __init__(self, client):
        self.client = client
    def read(self, key, default=None):
        return self.client.data_read(key, default)
    def write(self, key, value):
        return self.client.data_write(key, value)


class _AppsAPI:
    def __init__(self, client):
        self.client = client
    def list(self):
        return self.client.apps_list()
    def launch(self, app_id):
        return self.client.apps_launch(app_id)


class _ServicesAPI:
    def __init__(self, client):
        self.sound = _SoundAPI(client)
        self.monitor = _MonitorAPI(client)


class _SoundAPI:
    def __init__(self, client):
        self.client = client
    def play(self, name):
        return self.client.play_sound(name)


class _MonitorAPI:
    def __init__(self, client):
        self.client = client
    def snapshot(self):
        return self.client.monitor_snapshot()


class BITOS:
    """Single public BITOS API namespace; server-side operations only."""
    def __init__(self, client: BIPAPIClient | None = None):
        self.client = client or api
        self.system = _SystemAPI(self.client)
        self.files = _FilesAPI(self.client)
        self.data = _DataAPI(self.client)
        self.services = _ServicesAPI(self.client)
        self.events = self
        self.apps = _AppsAPI(self.client)

    def call(self, method, **params):
        return self.client.call(method, **params)

    def emit(self, event, **payload):
        return self.client.emit(event, **payload)


bitos = BITOS()

__all__ = ["BITOS", "BIPAPIClient", "BIPAPIError", "api", "bitos"]
