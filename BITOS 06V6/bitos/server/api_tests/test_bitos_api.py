import json
from pathlib import Path

import pytest

from bitos.server.bitos_api import BITOSAPI, BITOSAPIError


class FakeSecurity:
    def __init__(self):
        self.events = []

    def log_security_event(self, kind, message):
        self.events.append((kind, message))


class FakeSound:
    def __init__(self):
        self.played = []

    def play(self, name):
        self.played.append(name)
        return True


class FakeBITOS:
    def __init__(self, root):
        self.system_paths = {
            "root": str(root / "System"),
            "apps": str(root / "System" / "Apps"),
            "config": str(root / "System" / "Config"),
            "security": str(root / "System" / "Security"),
            "logs": str(root / "System" / "Logs"),
            "sounds": str(root / "System" / "Sounds"),
        }
        for path in self.system_paths.values():
            Path(path).mkdir(parents=True, exist_ok=True)
        self.version = "06V6"
        self.build = "Release"
        self.current_user = "User"
        self.security = FakeSecurity()
        self.sound_manager = FakeSound()


def make_api(tmp_path, app_id="sample.app", prompt=None):
    bitos = FakeBITOS(tmp_path)
    app_root = Path(bitos.system_paths["apps"]) / app_id
    app_root.mkdir(parents=True, exist_ok=True)
    return bitos, BITOSAPI(bitos, permission_prompt=prompt), app_root


def call(api, app_id, token, method, **params):
    return api._handle_transport_request(
        app_id, token, {"token": token, "method": method, "params": params}
    )


def test_api_id_rejects_dot_segments(tmp_path):
    _, api, _ = make_api(tmp_path)
    for value in (".", "..", "../outside", "", "bad/id"):
        with pytest.raises(BITOSAPIError):
            api.create_app_transport(value)
    api.close()


def test_api_token_is_required_and_scoped(tmp_path):
    _, api, _ = make_api(tmp_path)
    transport = api.create_app_transport("sample.app")
    try:
        with pytest.raises(BITOSAPIError, match="token"):
            api._handle_transport_request("sample.app", transport["token"],
                {"token": "wrong-token", "method": "system.info", "params": {}})
        with pytest.raises(BITOSAPIError, match="active"):
            call(api, "other.app", transport["token"], "system.info")
        assert call(api, "sample.app", transport["token"], "system.info")["api_version"] == "1.1"
    finally:
        api.close()


def test_global_disable_blocks_all_process_api_calls(tmp_path):
    _, api, _ = make_api(tmp_path)
    transport = api.create_app_transport("sample.app")
    try:
        api.set_enabled(False)
        with pytest.raises(BITOSAPIError, match="disabled"):
            call(api, "sample.app", transport["token"], "system.info")
    finally:
        api.close()


def test_default_ask_fails_closed_without_prompt(tmp_path):
    _, api, app_root = make_api(tmp_path)
    (app_root / "readme.txt").write_text("hello", encoding="utf-8")
    transport = api.create_app_transport("sample.app")
    try:
        with pytest.raises(BITOSAPIError, match="prompt is unavailable"):
            call(api, "sample.app", transport["token"], "files.read", path="readme.txt")
    finally:
        api.close()


def test_allow_once_does_not_persist_and_always_does(tmp_path):
    prompt_calls = []
    def prompt(app_id, capability, action, details, count):
        prompt_calls.append((app_id, capability, count))
        return "allow_once"

    _, api, app_root = make_api(tmp_path, prompt=prompt)
    (app_root / "readme.txt").write_text("hello", encoding="utf-8")
    transport = api.create_app_transport("sample.app")
    try:
        assert call(api, "sample.app", transport["token"], "files.read", path="readme.txt") == "hello"
        assert api.get_app_policy("sample.app", "files.read") == "ask"
        api.permission_prompt = lambda *args: "allow_always"
        assert call(api, "sample.app", transport["token"], "files.read", path="readme.txt") == "hello"
        assert api.get_app_policy("sample.app", "files.read") == "allow"
        assert prompt_calls[0][2] == 1
    finally:
        api.close()


def test_deny_policy_blocks_and_is_audited(tmp_path):
    bitos, api, app_root = make_api(tmp_path)
    (app_root / "readme.txt").write_text("hello", encoding="utf-8")
    api.set_app_policy("sample.app", "files.read", "deny")
    transport = api.create_app_transport("sample.app")
    try:
        with pytest.raises(BITOSAPIError, match="policy"):
            call(api, "sample.app", transport["token"], "files.read", path="readme.txt")
        assert Path(api.audit_file).is_file()
        assert bitos.security.events
    finally:
        api.close()


def test_app_mute_blocks_all_capabilities_until_unmuted(tmp_path):
    _, api, app_root = make_api(tmp_path)
    (app_root / "readme.txt").write_text("hello", encoding="utf-8")
    transport = api.create_app_transport("sample.app")
    try:
        api.set_app_policy("sample.app", "files.read", "allow")
        api.mute_app("sample.app", True)
        with pytest.raises(BITOSAPIError, match="policy"):
            call(api, "sample.app", transport["token"], "files.read", path="readme.txt")
        api.mute_app("sample.app", False)
        assert call(api, "sample.app", transport["token"], "files.read", path="readme.txt") == "hello"
    finally:
        api.close()


def test_file_operations_are_app_scoped_and_atomic(tmp_path):
    _, api, app_root = make_api(tmp_path)
    transport = api.create_app_transport("sample.app")
    api.set_app_policy("sample.app", "files.read", "allow")
    api.set_app_policy("sample.app", "files.write", "allow")
    try:
        result = call(api, "sample.app", transport["token"], "files.write", path="data/nested.txt", content="saved")
        assert result["written"] is True
        assert call(api, "sample.app", transport["token"], "files.read", path="data/nested.txt") == "saved"
        for invalid in ("../outside.txt", "/etc/passwd", "C:/Windows/win.ini", "data/../x"):
            with pytest.raises(BITOSAPIError):
                call(api, "sample.app", transport["token"], "files.read", path=invalid)
        assert (app_root / "data" / "nested.txt").read_text(encoding="utf-8") == "saved"
    finally:
        api.close()


def test_file_operations_reject_symlink_escape(tmp_path):
    _, api, app_root = make_api(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    try:
        (app_root / "escape").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is not permitted on this host")
    api.set_app_policy("sample.app", "files.read", "allow")
    transport = api.create_app_transport("sample.app")
    try:
        with pytest.raises(BITOSAPIError):
            call(api, "sample.app", transport["token"], "files.read", path="escape/secret.txt")
    finally:
        api.close()


def test_data_store_is_scoped_and_rejects_traversal(tmp_path):
    _, api, app_root = make_api(tmp_path)
    context = api.bind_server("sample.app")
    try:
        context.write_data("settings/config.json", {"enabled": True})
        assert context.read_data("settings/config.json") == {"enabled": True}
        assert (app_root / "data" / "settings" / "config.json").is_file()
        with pytest.raises(BITOSAPIError):
            context.write_data("../outside.json", {"bad": True})
    finally:
        context.close()
        api.close()


def test_server_api_exposes_no_ui_objects_or_raw_security_manager(tmp_path):
    bitos, api, _ = make_api(tmp_path)
    context = api.bind_server("sample.app")
    try:
        assert set(context.system_paths) == {"apps", "config", "sounds"}
        assert context.get_service("security").__class__.__name__ == "_SecurityService"
        with pytest.raises(KeyError):
            context.get_service("ui")
        assert not hasattr(context, "root")
        assert not hasattr(context, "canvas")
        assert not hasattr(context, "create_window")
    finally:
        context.close()
        api.close()


def test_server_api_event_bus_and_cleanup(tmp_path):
    bitos, api, _ = make_api(tmp_path)
    (Path(bitos.system_paths["apps"]) / "receiver.app").mkdir()
    (Path(bitos.system_paths["apps"]) / "sender.app").mkdir()
    receiver = api.bind_server("receiver.app")
    sender = api.bind_server("sender.app")
    events = []
    receiver.on("test.changed", lambda **payload: events.append(payload))
    try:
        assert sender.emit("test.changed", value=42) == 1
        assert events == [{"value": 42}]
        receiver.close()
        assert sender.emit("test.changed", value=43) == 0
    finally:
        sender.close()
        api.close()


def test_server_api_close_cancels_scheduled_callbacks(tmp_path):
    _, api, app_root = make_api(tmp_path)
    context = api.bind_server("sample.app")
    executed = []
    context.schedule(100, lambda: executed.append(True))
    context.close()
    import time
    time.sleep(0.15)
    assert executed == []
    api.close()


def test_rpc_sdk_uses_loopback_transport(tmp_path, monkeypatch):
    from bitos.server.bip_api_client import BIPAPIClient, BITOS as SDKBITOS

    _, api, app_root = make_api(tmp_path)
    (app_root / "note.txt").write_text("via sdk", encoding="utf-8")
    api.set_app_policy("sample.app", "files.read", "allow")
    api.set_app_policy("sample.app", "system.log", "allow")
    transport = api.create_app_transport("sample.app")
    monkeypatch.setenv("BITOS_BIP_APP_ID", "sample.app")
    monkeypatch.setenv("BITOS_API_HOST", transport["host"])
    monkeypatch.setenv("BITOS_API_PORT", str(transport["port"]))
    monkeypatch.setenv("BITOS_API_TOKEN", transport["token"])
    monkeypatch.setenv("BITOS_API_VERSION", transport["api_version"])
    monkeypatch.delenv("BITOS_API_DISABLED", raising=False)
    try:
        sdk = SDKBITOS(BIPAPIClient())
        assert sdk.system.info()["name"] == "BITOS"
        assert sdk.files.read("note.txt") == "via sdk"
        sdk.system.log("hello from BIP")
    finally:
        api.close()


def test_settings_are_persistent_and_corruption_resets_to_ask(tmp_path):
    _, api, _ = make_api(tmp_path)
    api.set_app_policy("sample.app", "files.read", "allow")
    settings_file = api.settings_file
    api.close()
    api2 = BITOSAPI(FakeBITOS(tmp_path))
    try:
        assert api2.get_app_policy("sample.app", "files.read") == "allow"
        api2.settings_file.write_text("{broken", encoding="utf-8")
        api3 = BITOSAPI(FakeBITOS(tmp_path))
        try:
            assert api3.get_app_policy("sample.app", "files.read") == "ask"
        finally:
            api3.close()
    finally:
        api2.close()


def test_server_api_compatibility_services_and_call_later(tmp_path):
    bitos, api, _ = make_api(tmp_path)

    class Tasks:
        active_count = 2
        def __init__(self):
            self.submitted = []
        def submit(self, function, *args, automatic=False, **kwargs):
            self.submitted.append((function, args, automatic, kwargs))
            return "future"

    bitos.task_manager = Tasks()
    context = api.bind_server("sample.app")
    try:
        tasks = context.get_service("tasks")
        assert tasks.active_count == 2
        assert tasks.submit(lambda: 1) == "future"
        assert bitos.task_manager.submitted[0][2] is False
        completed = []
        timer = context.call_later(5, lambda: completed.append(True))
        timer.join(timeout=1)
        assert completed == [True]
    finally:
        context.close()
        api.close()


def test_app_root_rejects_symlinked_mods_parent(tmp_path):
    bitos, api, _ = make_api(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "mod.app").mkdir()
    direct = Path(bitos.system_paths["apps"]) / "sample.app"
    direct.rename(Path(bitos.system_paths["apps"]) / "sample.keep")
    mods_parent = Path(bitos.system_paths["apps"]) / "Mods"
    try:
        mods_parent.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        api.close()
        pytest.skip("Symlink creation is not permitted on this host")
    try:
        with pytest.raises(BITOSAPIError, match="symbolic links|link"):
            api._app_root("mod.app")
    finally:
        api.close()


def test_closed_api_rejects_new_server_contexts(tmp_path):
    _, api, _ = make_api(tmp_path)
    api.close()
    with pytest.raises(BITOSAPIError, match="shutting down"):
        api.bind_server("sample.app")


def test_process_exit_closes_only_its_own_transport(tmp_path):
    import threading
    import time

    _, api, _ = make_api(tmp_path)
    first = api.create_app_transport("sample.app")
    second = api.create_app_transport("sample.app")

    class Process:
        def __init__(self):
            self.done = threading.Event()
        def wait(self):
            self.done.wait(2)

    p1, p2 = Process(), Process()
    api.register_process("sample.app", p1, token=first["token"])
    api.register_process("sample.app", p2, token=second["token"])
    try:
        p1.done.set()
        deadline = time.time() + 2
        while time.time() < deadline:
            with api._transport_lock:
                live = [item["token"] for item in api._transports.values()]
            if first["token"] not in live:
                break
            time.sleep(0.01)
        with api._transport_lock:
            live = [item["token"] for item in api._transports.values()]
        assert first["token"] not in live
        assert second["token"] in live
    finally:
        p2.done.set()
        api.close()


def test_bip_launch_receives_sdk_import_path_and_per_process_api(tmp_path, monkeypatch):
    import os
    import threading
    from pathlib import Path
    from bitos.server.bip_api_client import BIPAPIClient
    from bitos.server.updates import BipInstaller

    bitos, api, app_root = make_api(tmp_path)
    bitos.api = api
    (app_root / "main.py").write_text("pass", encoding="utf-8")

    class Process:
        def __init__(self):
            self.done = threading.Event()
        def wait(self):
            self.done.wait(2)

    process = Process()
    captured = {}
    def fake_popen(args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return process

    monkeypatch.setattr("bitos.server.updates.subprocess.Popen", fake_popen)
    installer = BipInstaller(None, bitos)
    installer.installed_apps["sample.app"] = {"name": "Sample", "main": "main.py"}
    try:
        ok, message = installer.launch_app("sample.app")
        assert ok, message
        env = captured["kwargs"]["env"]
        assert env["BITOS_BIP_APP_ID"] == "sample.app"
        assert env["BITOS_API_HOST"] == "127.0.0.1"
        project_root = str(Path(__file__).resolve().parents[3])
        assert env["BITOS_HOME"] == project_root
        assert project_root in env["PYTHONPATH"].split(os.pathsep)

        for key in ("BITOS_BIP_APP_ID", "BITOS_API_HOST", "BITOS_API_PORT", "BITOS_API_TOKEN", "BITOS_API_VERSION"):
            monkeypatch.setenv(key, env[key])
        monkeypatch.delenv("BITOS_API_DISABLED", raising=False)
        client = BIPAPIClient()
        assert client.system_info()["app_id"] == "sample.app"
    finally:
        process.done.set()
        api.close()


def test_sdk_supports_documented_two_mib_file_payloads(tmp_path, monkeypatch):
    from bitos.server.bip_api_client import BIPAPIClient

    _, api, app_root = make_api(tmp_path)
    api.set_app_policy("sample.app", "files.write", "allow")
    api.set_app_policy("sample.app", "files.read", "allow")
    transport = api.create_app_transport("sample.app")
    for key, value in {
        "BITOS_BIP_APP_ID": "sample.app",
        "BITOS_API_HOST": transport["host"],
        "BITOS_API_PORT": str(transport["port"]),
        "BITOS_API_TOKEN": transport["token"],
        "BITOS_API_VERSION": transport["api_version"],
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("BITOS_API_DISABLED", raising=False)
    try:
        client = BIPAPIClient()
        content = "Ж" * 600_000
        assert client.file_write("large.txt", content)["written"] is True
        assert client.file_read("large.txt") == content
        assert (app_root / "large.txt").stat().st_size == len(content.encode("utf-8"))
    finally:
        api.close()


def test_audit_redacts_nested_sensitive_values(tmp_path):
    _, api, _ = make_api(tmp_path)
    try:
        cleaned = api._safe_details({
            "operation": "test",
            "context": {"account": "sample", "credentials": {"password": "hidden"}},
            "items": [{"api_key": "hidden", "label": "ok"}],
        })
        encoded = json.dumps(cleaned, ensure_ascii=False)
        assert "hidden" not in encoded
        assert "[redacted]" in encoded
    finally:
        api.close()


def test_data_store_rejects_symlink_escape(tmp_path):
    _, api, app_root = make_api(tmp_path)
    outside = tmp_path / "private"
    outside.mkdir()
    (outside / "secret.json").write_text('{"secret": true}', encoding="utf-8")
    try:
        (app_root / "data").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        api.close()
        pytest.skip("Symlink creation is not permitted on this host")
    try:
        with pytest.raises(BITOSAPIError):
            api.bind_server("sample.app")
    finally:
        api.close()


def test_transport_data_api_does_not_leave_server_contexts_open(tmp_path):
    _, api, app_root = make_api(tmp_path)
    api.set_app_policy("sample.app", "data.write", "allow")
    api.set_app_policy("sample.app", "data.read", "allow")
    transport = api.create_app_transport("sample.app")
    try:
        written = call(api, "sample.app", transport["token"], "data.write",
                       key="settings.json", value={"theme": "Базовая"})
        assert Path(written).is_file()
        assert call(api, "sample.app", transport["token"], "data.read",
                    key="settings.json") == {"theme": "Базовая"}
        assert (app_root / "data" / "settings.json").is_file()
        assert "sample.app" not in api._contexts
    finally:
        api.close()


def test_bip_installer_rejects_path_traversal_and_installs_valid_package(tmp_path):
    from bitos.server.updates import BipInstaller

    bitos = FakeBITOS(tmp_path)
    installer = BipInstaller(None, bitos)
    bad = tmp_path / "bad.bip"
    bad.write_text(
        "---METADATA---\nid: bad.app\nmain: ../../outside.py\n---CODE---\nprint('bad')\n",
        encoding="utf-8",
    )
    ok, _ = installer.install_bip(str(bad))
    assert not ok

    good = tmp_path / "good.bip"
    good.write_text(
        "---METADATA---\nid: demo.app\nname: Demo\nversion: 1.0\nmain: main.py\n---CODE---\nprint('hello')\n",
        encoding="utf-8",
    )
    ok, info = installer.install_bip(str(good))
    assert ok, info
    app_root = Path(installer.apps_path) / "demo.app"
    assert (app_root / "main.py").read_text(encoding="utf-8").strip() == "print('hello')"
    assert json.loads((app_root / "package.json").read_text(encoding="utf-8"))["id"] == "demo.app"


def test_bip_installer_rejects_symlinked_package_metadata(tmp_path):
    from bitos.server.updates import BipInstaller

    bitos = FakeBITOS(tmp_path)
    installer = BipInstaller(None, bitos)
    app_root = Path(installer.apps_path) / "demo.app"
    app_root.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside-package.json"
    outside.write_text('{"owner": "outside"}', encoding="utf-8")
    try:
        (app_root / "package.json").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is not permitted on this host")

    package = tmp_path / "demo.bip"
    package.write_text(
        "---METADATA---\nid: demo.app\nmain: main.py\n---CODE---\nprint('hello')\n",
        encoding="utf-8",
    )
    ok, message = installer.install_bip(str(package))
    assert not ok
    assert json.loads(outside.read_text(encoding="utf-8"))["owner"] == "outside"


def test_closed_server_context_cannot_recreate_listeners_or_use_services(tmp_path):
    _, api, _ = make_api(tmp_path)
    context = api.bind_server("sample.app")
    sound = context.get_service("sound")
    context.close()
    with pytest.raises(BITOSAPIError, match="context is closed"):
        context.on("test.event", lambda: None)
    with pytest.raises(BITOSAPIError, match="context is closed"):
        context.get_path("apps")
    with pytest.raises(BITOSAPIError, match="context is closed"):
        sound.play("success")
    assert not api._listeners
    api.close()


def test_monitor_service_rpc_returns_snapshot(tmp_path):
    _, api, _ = make_api(tmp_path)
    api.set_app_policy("sample.app", "service.monitor", "allow")
    transport = api.create_app_transport("sample.app")
    try:
        snapshot = call(api, "sample.app", transport["token"], "service.monitor.snapshot")
        assert set(snapshot) == {"battery", "drives"}
        assert isinstance(snapshot["drives"], list)
    finally:
        api.close()


def test_apps_list_and_launch_require_separate_capabilities(tmp_path, monkeypatch):
    from bitos.server.updates import BipInstaller

    bitos, api, _ = make_api(tmp_path)
    apps_file = Path(bitos.system_paths["apps"]) / "installed.json"
    apps_file.write_text(json.dumps({
        "demo.app": {"name": "Demo", "version": "1.0", "icon": "📦", "main": "main.py"}
    }), encoding="utf-8")
    transport = api.create_app_transport("sample.app")
    launched = []
    monkeypatch.setattr(BipInstaller, "launch_app",
                        lambda self, app_id: (launched.append(app_id) or True, "Запущено"))
    try:
        with pytest.raises(BITOSAPIError):
            call(api, "sample.app", transport["token"], "apps.list")
        api.set_app_policy("sample.app", "apps.list", "allow")
        assert call(api, "sample.app", transport["token"], "apps.list")[0]["id"] == "demo.app"
        with pytest.raises(BITOSAPIError):
            call(api, "sample.app", transport["token"], "apps.launch", app_id="demo.app")
        api.set_app_policy("sample.app", "apps.launch", "allow")
        result = call(api, "sample.app", transport["token"], "apps.launch", app_id="demo.app")
        assert result["launched"] is True
        assert launched == ["demo.app"]
    finally:
        api.close()


def test_apps_launch_rejects_self_and_invalid_ids(tmp_path):
    _, api, _ = make_api(tmp_path)
    transport = api.create_app_transport("sample.app")
    try:
        api.set_app_policy("sample.app", "apps.launch", "allow")
        with pytest.raises(BITOSAPIError):
            call(api, "sample.app", transport["token"], "apps.launch", app_id="sample.app")
        with pytest.raises(BITOSAPIError):
            call(api, "sample.app", transport["token"], "apps.launch", app_id="../outside")
    finally:
        api.close()


def test_update_manager_limits_updates_to_06v6_program_files():
    from bitos.server.updates import UpdateManager

    allowed = (
        "main.pyw", "bitos/server/core.py", "bitos/ui/windows.py",
        "bitos/system/Sounds/startup.wav", "bitos/system/Config/wallpapers/buinw1.png",
        "BIP System Diagnostics.bip", "bitos/system/Services/new_service.py",
        "bitos/extensions/plug.py",
    )
    blocked = (
        "../main.pyw", "BETA 06V6/bitos/server/core.py", "BITOS 05V6.py",
        "bitos/system/Config/theme.cfg", "bitos/system/Apps/installed.json",
        "bitos/system/Logs/access.log", "bitos/system/Temp/updates/a.zip",
    )
    assert all(UpdateManager._is_managed_path(path) for path in allowed)
    assert not any(UpdateManager._is_managed_path(path) for path in blocked)


def test_update_manager_git_blob_sha_matches_git_object_format():
    from bitos.server.updates import UpdateManager

    assert UpdateManager._git_blob_sha(b"hello") == "b6fc4c620b67d95f953a5c1c1230aaab5db5a1b0"


def test_sdk_exposes_permission_scoped_app_discovery(tmp_path, monkeypatch):
    from bitos.server.bip_api_client import BITOS as SDKBITOS

    bitos, api, _ = make_api(tmp_path)
    apps_file = Path(bitos.system_paths["apps"]) / "installed.json"
    apps_file.write_text(json.dumps({
        "demo.app": {"name": "Demo", "version": "1.0", "icon": "📦", "main": "main.py"}
    }), encoding="utf-8")
    transport = api.create_app_transport("sample.app")
    for key, value in {
        "BITOS_BIP_APP_ID": "sample.app",
        "BITOS_API_HOST": transport["host"],
        "BITOS_API_PORT": str(transport["port"]),
        "BITOS_API_TOKEN": transport["token"],
        "BITOS_API_VERSION": transport["api_version"],
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("BITOS_API_DISABLED", raising=False)
    api.set_app_policy("sample.app", "apps.list", "allow")
    try:
        assert SDKBITOS().apps.list()[0]["id"] == "demo.app"
    finally:
        api.close()


def test_read_only_system_diagnostics_reports_checks_and_update_scope(tmp_path):
    bitos, api, _ = make_api(tmp_path)
    transport = api.create_app_transport("sample.app")
    api.set_app_policy("sample.app", "system.diagnostics", "allow")
    try:
        result = call(api, "sample.app", transport["token"], "system.diagnostics")
        assert isinstance(result["checks"], list)
        assert result["passed"] + result["failed"] == len(result["checks"])
        scope = next(item for item in result["checks"] if item["name"] == "Обновлятор: границы 06V6")
        assert scope["ok"] is True
    finally:
        api.close()


def test_update_boot_guard_rolls_back_after_three_failed_starts(tmp_path):
    from bitos.server.updates import check_boot_guard

    root = tmp_path / "BITOS 06V6"
    config = root / "bitos" / "system" / "Config"
    temp = root / "bitos" / "system" / "Temp" / "updates"
    backup = temp / "rollback_test"
    saved = backup / "files" / "main.pyw"
    saved.parent.mkdir(parents=True)
    config.mkdir(parents=True)
    saved.write_text("stable version", encoding="utf-8")
    (backup / "backup_index.json").write_text(
        json.dumps({"items": [{"path": "main.pyw", "existed": True}]}), encoding="utf-8"
    )
    (root / "main.pyw").write_text("broken version", encoding="utf-8")
    guard = config / "update_boot_guard.json"
    guard.write_text(json.dumps({"attempts": 0, "backup_dir": str(backup)}), encoding="utf-8")

    assert check_boot_guard(root) is None
    assert check_boot_guard(root) is None
    warning = check_boot_guard(root)
    assert "восстановлен" in warning
    assert (root / "main.pyw").read_text(encoding="utf-8") == "stable version"
    assert not guard.exists()


def test_bip_installer_rejects_python_syntax_errors(tmp_path):
    from bitos.server.updates import BipInstaller

    installer = BipInstaller(None, FakeBITOS(tmp_path))
    package = tmp_path / "syntax-error.bip"
    package.write_text(
        "---METADATA---\nid: syntax.bad\nmain: main.py\n---CODE---\ndef broken(:\n    pass\n",
        encoding="utf-8",
    )
    ok, message = installer.install_bip(str(package))
    assert not ok
    assert "Синтаксическая ошибка" in message


def _load_restart_helper():
    import importlib.util
    from importlib.machinery import SourceFileLoader

    path = Path(__file__).resolve().parents[2] / "system" / "restart.pyw"
    loader = SourceFileLoader("bitos_restart_test_module", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_restart_helper_uses_git_blob_nul_header():
    import hashlib

    restart = _load_restart_helper()
    payload = b"hello"
    expected = hashlib.sha1(b"blob 5\\0hello").hexdigest()
    assert restart.git_blob_sha(payload) == expected


def test_restart_apply_archive_accepts_valid_git_blob_and_updates_manifest(tmp_path, monkeypatch):
    import hashlib
    import zipfile

    restart = _load_restart_helper()
    root = tmp_path / "BITOS 06V6"
    system = root / "bitos" / "system"
    config = system / "Config"
    temp = system / "Temp" / "updates"
    config.mkdir(parents=True)
    temp.mkdir(parents=True)
    (root / "main.pyw").write_text("old version", encoding="utf-8")
    monkeypatch.setattr(restart, "INSTALL_ROOT", root)
    monkeypatch.setattr(restart, "SYSTEM_ROOT", system)
    monkeypatch.setattr(restart, "TEMP_ROOT", temp)
    monkeypatch.setattr(restart, "CONFIG_ROOT", config)

    payload = b"new version"
    manifest = {
        "schema": 1,
        "commit": "a" * 40,
        "files": {"main.pyw": hashlib.sha256(payload).hexdigest()},
        "git_blobs": {"main.pyw": hashlib.sha1(b"blob 11\\0" + payload).hexdigest()},
        "deleted": [],
        "tracked_files": ["main.pyw"],
    }
    archive_path = temp / "valid-update.zip"
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("payload/main.pyw", payload)

    backup = restart.apply_archive(archive_path)
    assert (root / "main.pyw").read_bytes() == payload
    assert (config / "update_boot_guard.json").is_file()
    saved_manifest = json.loads((config / "update_manifest.json").read_text(encoding="utf-8"))
    assert saved_manifest["commit"] == "a" * 40
    assert saved_manifest["tracked_files"] == ["main.pyw"]
    assert (backup / "files" / "main.pyw").read_text(encoding="utf-8") == "old version"


def test_restart_apply_archive_rejects_wrong_git_blob_before_touching_install(tmp_path, monkeypatch):
    import hashlib
    import zipfile

    restart = _load_restart_helper()
    root = tmp_path / "BITOS 06V6"
    system = root / "bitos" / "system"
    config = system / "Config"
    temp = system / "Temp" / "updates"
    config.mkdir(parents=True)
    temp.mkdir(parents=True)
    original = root / "main.pyw"
    original.write_text("stable version", encoding="utf-8")
    monkeypatch.setattr(restart, "INSTALL_ROOT", root)
    monkeypatch.setattr(restart, "SYSTEM_ROOT", system)
    monkeypatch.setattr(restart, "TEMP_ROOT", temp)
    monkeypatch.setattr(restart, "CONFIG_ROOT", config)

    payload = b"tampered version"
    manifest = {
        "schema": 1,
        "commit": "b" * 40,
        "files": {"main.pyw": hashlib.sha256(payload).hexdigest()},
        "git_blobs": {"main.pyw": "0" * 40},
        "deleted": [],
        "tracked_files": ["main.pyw"],
    }
    archive_path = temp / "invalid-update.zip"
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("payload/main.pyw", payload)

    with pytest.raises(RuntimeError, match="Git blob SHA"):
        restart.apply_archive(archive_path)
    assert original.read_text(encoding="utf-8") == "stable version"
    assert not config.joinpath("update_boot_guard.json").exists()
