# BITOS API (server-side)

BITOS exposes one API for BIP applications. There is no separate UI API. The API is version 1.1 and
never exposes Tk objects, windows, widgets, canvas instances, arbitrary Python
attribute dispatch, unrestricted host paths, or raw security-manager objects.

## Availability

A BIP application receives a short-lived, app-scoped loopback endpoint only when
it is launched through `BipInstaller.launch_app` from BITOS. The launcher passes
these environment variables:

- `BITOS_BIP_APP_ID`
- `BITOS_API_HOST` (`127.0.0.1` only)
- `BITOS_API_PORT`
- `BITOS_API_TOKEN` (random per launch)
- `BITOS_API_VERSION`

Import the public SDK from the installed BITOS package:

```python
from bitos.server.bip_api_client import bitos

info = bitos.system.info()
bitos.data.write("settings.json", {"first_run": False})
```

Requests are authenticated with the launch token, scoped to the calling app,
limited to 3 MiB per transport message (individual file and data payload limits are lower), checked against per-capability policies, and written to the
BITOS API audit log. Default policy is `ask`; without an available system prompt,
requests are denied. A permission can be allowed once, always, or denied. The
system can also mute all API calls from one app or disable the API globally.

## Public operations

| SDK call | Capability | Description |
|---|---|---|
| `bitos.system.info()` | Public | BITOS version, build, API version and caller ID |
| `bitos.files.read(path)` | `files.read` | Read UTF-8 text inside the app's own directory (max 2 MiB) |
| `bitos.files.write(path, text)` | `files.write` | Atomic UTF-8 text write inside the app's own directory (max 2 MiB) |
| `bitos.data.read(key, default=None)` | `data.read` | Read JSON from the app's private `data/` directory |
| `bitos.data.write(key, value)` | `data.write` | Atomically write JSON to the app's private `data/` directory |
| `bitos.system.log(message)` | `system.log` | Write a bounded diagnostic message to the API audit log |
| `bitos.system.audit(action, details=None)` | `system.audit` | Record an application audit event |
| `bitos.services.sound.play(name)` | `service.sound` | Play an allow-listed bundled BITOS sound |
| `bitos.services.monitor.snapshot()` | `service.monitor` | Read a one-shot battery/removable-drive snapshot |
| `bitos.events.emit(event, **payload)` | `events.emit` | Publish a JSON event to in-process BITOS API subscribers |
| `bitos.apps.list()` | `apps.list` | List installed BIP apps using safe metadata only |
| `bitos.system.diagnostics()` | `system.diagnostics` | Read-only checks of BITOS services, folders, API state, installed BIP app files and updater scope |
| `bitos.apps.launch(app_id)` | `apps.launch` | Launch one installed BIP app through BITOS; requires a separate permission |

## In-process server API

Trusted server-side modules can bind an application context with
`BITOSAPI.bind_server(app_id)`. The context exposes `version`, `user`, a filtered
read-only copy of `system_paths`, `log`, `audit`, `read_data`, `write_data`,
`get_path`, `get_service`, `on`, `emit`, and `schedule`. `schedule` runs server-side
callbacks on a daemon timer and is cancelled when the context is closed. No UI
loop scheduling or UI components are part of this API.

The `sound`, `monitor`, and `security` service names return restricted facades,
not internal BITOS manager objects. Unknown services and paths are rejected.

## Security boundaries

- A package ID must match the safe identifier format and may not be `.` or `..`.
- The transport binds only to `127.0.0.1`; each launch gets its own random token.
- Paths are resolved and checked against the package root; absolute paths,
  traversal, and symlink escapes are rejected.
- The API accepts only explicit method names and known parameter types.
- Each capability defaults to `ask`; prompt failures and unavailable prompts fail closed.
- System diagnostics are read-only and do not execute, repair, delete or modify files.
- App discovery and app launching are separate capabilities. Launching is limited
  to installed BIP app IDs; an app cannot launch itself through this API.
- Audit records redact token, password, secret, PIN and content fields.
- API transport is stopped when the launched BIP process exits or BITOS shuts down.

The API is a permission and compatibility boundary, not a sandbox for arbitrary
Python code. BIP code is still executable code and should only be installed from
sources the user trusts.
