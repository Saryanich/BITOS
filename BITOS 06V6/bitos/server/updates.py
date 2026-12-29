import os
import sys
import json
import time
import shutil
import zipfile
import io
import threading
import subprocess
import platform
import re
import sys
from datetime import datetime
from pathlib import Path

from bitos.server.bitos_api import BITOSAPI, BITOSAPIError

try:
    import requests
    REQUESTS_AVAILABLE = True
except ImportError:
    REQUESTS_AVAILABLE = False


class _HTTPResponse:
    def __init__(self, status_code, headers, content):
        self.status_code = int(status_code)
        self.headers = headers
        self.content = content

    def raise_for_status(self):
        if not 200 <= self.status_code < 300:
            raise RuntimeError(f"GitHub HTTP {self.status_code}")

    def json(self):
        return json.loads(self.content.decode("utf-8"))


def _github_get(url, timeout=20, headers=None):
    """GET helper that works with requests or the Python standard library."""
    if REQUESTS_AVAILABLE:
        return requests.get(url, timeout=timeout, headers=headers or {})
    from urllib.request import Request, urlopen
    request = Request(url, headers=headers or {}, method="GET")
    with urlopen(request, timeout=timeout) as response:
        return _HTTPResponse(response.status, response.headers, response.read())


class BipInstaller:
    """Установщик .bip пакетов"""
    def __init__(self, parent, bitos):
        self.parent = parent
        self.bitos = bitos
        self.last_process = None
        self.apps_path = os.path.join(bitos.system_paths["root"], "Apps")
        self.installed_db = os.path.join(self.apps_path, "installed.json")
        self.start_menu_db = os.path.join(bitos.system_paths["config"], "start_menu_apps.json")
        os.makedirs(self.apps_path, exist_ok=True)
        self.installed_apps = self.load_installed()
        self.start_menu_apps = self.load_start_menu_apps()

    def load_installed(self):
        if os.path.exists(self.installed_db):
            try:
                with open(self.installed_db, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except Exception:
                return {}
        return {}

    def save_installed(self):
        try:
            with open(self.installed_db, 'w', encoding='utf-8') as f:
                json.dump(self.installed_apps, f, indent=4, ensure_ascii=False)
        except Exception:
            pass

    def load_start_menu_apps(self):
        if os.path.exists(self.start_menu_db):
            try:
                with open(self.start_menu_db, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except Exception:
                return []
        return []

    def save_start_menu_apps(self):
        try:
            with open(self.start_menu_db, 'w', encoding='utf-8') as f:
                json.dump(self.start_menu_apps, f, indent=4, ensure_ascii=False)
        except Exception:
            pass

    def get_start_menu_apps(self):
        """Return installed shortcuts only when their app still exists."""
        result = []
        for item in self.start_menu_apps:
            if not isinstance(item, dict):
                continue
            app_id = str(item.get('id', ''))
            if app_id in self.installed_apps:
                info = self.installed_apps[app_id]
                result.append({'id': app_id, 'name': info.get('name', item.get('name', app_id)),
                               'icon': info.get('icon', item.get('icon', '📦'))})
        return result

    def add_to_desktop(self, app_id):
        """Create a persistent desktop shortcut for a BIP app."""
        info = self.installed_apps.get(app_id)
        if not info:
            return False, 'Приложение не установлено'
        shortcut_file = os.path.join(self.bitos.system_paths['config'], 'desktop_shortcuts.json')
        try:
            try:
                with open(shortcut_file, 'r', encoding='utf-8') as stream:
                    shortcuts = json.load(stream)
                if not isinstance(shortcuts, list):
                    shortcuts = []
            except Exception:
                shortcuts = []
            if any(item.get('command') == f'bip:{app_id}' for item in shortcuts if isinstance(item, dict)):
                return True, 'Ярлык уже существует'
            occupied = {(item.get('grid_x', 0), item.get('grid_y', 0))
                        for item in shortcuts if isinstance(item, dict)}
            gx, gy = 0, 0
            while (gx, gy) in occupied:
                gx += 1
                if gx >= 10:
                    gx, gy = 0, gy + 1
            shortcuts.append({'icon': info.get('icon', '📦'), 'text': info.get('name', app_id),
                              'grid_x': gx, 'grid_y': gy, 'icon_id': f'{app_id}_{int(datetime.now().timestamp())}',
                              'command': f'bip:{app_id}'})
            with open(shortcut_file, 'w', encoding='utf-8') as stream:
                json.dump(shortcuts, stream, indent=2, ensure_ascii=False)
            return True, 'Ярлык добавлен'
        except Exception as exc:
            return False, str(exc)

    def install_bip(self, bip_path):
        if not os.path.isfile(bip_path) or not str(bip_path).lower().endswith('.bip'):
            return False, "Файл не найден или не является .bip"
        try:
            if os.path.getsize(bip_path) > 8 * 1024 * 1024:
                return False, "Размер BIP-пакета превышает 8 МБ"
            with open(bip_path, 'r', encoding='utf-8-sig') as f:
                content = f.read()
            metadata = {}
            code = ""
            in_meta, in_code = False, False
            for line in content.splitlines():
                if line.strip() == '---METADATA---':
                    in_meta, in_code = True, False
                    continue
                elif line.strip() == '---CODE---':
                    in_meta, in_code = False, True
                    continue
                if in_meta and ':' in line:
                    k, v = line.split(':', 1)
                    metadata[k.strip()] = v.strip()
                elif in_code:
                    code += line + '\n'
            
            app_id = str(metadata.get('id', '')).strip()
            try:
                BITOSAPI._validate_app_id(app_id)
            except BITOSAPIError:
                return False, "Некорректный ID приложения в метаданных"
            main_name = str(metadata.get('main', 'main.pyw')).replace('\\', '/')
            if (not main_name or main_name.startswith('/') or re.match(r'^[A-Za-z]:', main_name)
                    or os.path.isabs(main_name) or any(part in ('..', '', '.') for part in main_name.split('/'))):
                return False, "Некорректный путь главного файла приложения"
            apps_path = Path(self.apps_path)
            if apps_path.is_symlink():
                return False, "Каталог Apps не может быть символической ссылкой"
            apps_root = apps_path.resolve()
            app_candidate = apps_path / app_id
            try:
                BITOSAPI._reject_link_components(apps_path, app_candidate)
            except BITOSAPIError:
                return False, "Недопустимый путь каталога приложения"
            app_dir_path = app_candidate.resolve()
            try:
                app_dir_path.relative_to(apps_root)
            except ValueError:
                return False, "Недопустимый путь приложения"
            app_dir = str(app_dir_path)
            os.makedirs(app_dir, exist_ok=True)
            try:
                main_path_obj = BITOSAPI._safe_relative_path(app_dir_path, main_name)
                package_file = BITOSAPI._safe_relative_path(app_dir_path, 'package.json')
            except BITOSAPIError:
                return False, "Недопустимый путь файла приложения"
            if main_name.lower().endswith((".py", ".pyw")):
                try:
                    compile(code, main_name, "exec")
                except (SyntaxError, UnicodeError) as exc:
                    return False, f"Синтаксическая ошибка в BIP-приложении: {exc}"
            main_path = str(main_path_obj)
            os.makedirs(os.path.dirname(main_path), exist_ok=True)
            # Replace files atomically so an interrupted install cannot leave a partial script.
            for target, payload in (
                (package_file, json.dumps(metadata, indent=4, ensure_ascii=False)),
                (Path(main_path), code),
            ):
                temp = target.with_name(target.name + '.bitos-install-' + os.urandom(8).hex())
                try:
                    with temp.open('x', encoding='utf-8', newline='') as stream:
                        stream.write(payload)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temp, target)
                finally:
                    try:
                        temp.unlink(missing_ok=True)
                    except OSError:
                        pass
            self.installed_apps[app_id] = {
                'name': metadata.get('name', app_id),
                'version': metadata.get('version', '1.0'),
                'icon': metadata.get('icon', '📦'),
                'main': main_name,
                'path': app_dir
            }
            self.save_installed()
            self.add_to_start_menu(app_id, self.installed_apps[app_id]['name'], self.installed_apps[app_id]['icon'])
            return True, metadata
        except Exception as e:
            return False, str(e)

    def add_to_start_menu(self, app_id, name, icon):
        for a in self.start_menu_apps:
            if a.get('id') == app_id:
                return
        self.start_menu_apps.append({'id': app_id, 'name': name, 'icon': icon})
        self.save_start_menu_apps()

    def uninstall_app(self, app_id):
        """Remove one installed BIP package and its BITOS shortcuts."""
        try:
            BITOSAPI._validate_app_id(app_id)
        except BITOSAPIError:
            raise ValueError("Некорректный ID приложения")
        info = self.installed_apps.get(app_id)
        if not info:
            raise ValueError("Приложение не найдено")
        apps_root = Path(self.apps_path)
        if apps_root.is_symlink():
            raise ValueError("Каталог Apps не может быть символической ссылкой")
        app_root = apps_root / app_id
        BITOSAPI._reject_link_components(apps_root, app_root)
        app_root.resolve().relative_to(apps_root.resolve())
        api = getattr(self.bitos, "api", None)
        if api is not None:
            try:
                api.stop_transport_for_app(app_id)
            except Exception:
                pass
        if app_root.exists():
            shutil.rmtree(app_root)
        self.installed_apps.pop(app_id, None)
        self.start_menu_apps = [item for item in self.start_menu_apps
                                if isinstance(item, dict) and item.get("id") != app_id]
        self.save_installed()
        self.save_start_menu_apps()
        shortcut_file = Path(self.bitos.system_paths["config"]) / "desktop_shortcuts.json"
        try:
            shortcuts = json.loads(shortcut_file.read_text(encoding="utf-8")) if shortcut_file.is_file() else []
            if isinstance(shortcuts, list):
                shortcuts = [item for item in shortcuts
                             if not (isinstance(item, dict) and item.get("command") == f"bip:{app_id}")]
                shortcut_file.write_text(json.dumps(shortcuts, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
        return f"Приложение {info.get('name', app_id)} удалено"

    def launch_app(self, app_id):
        try:
            BITOSAPI._validate_app_id(app_id)
        except BITOSAPIError:
            return False, "Некорректный ID приложения"
        if app_id not in self.installed_apps:
            return False, "Приложение не найдено"
        info = self.installed_apps[app_id]
        try:
            apps_path = Path(self.apps_path)
            if apps_path.is_symlink():
                return False, "Каталог Apps не может быть символической ссылкой"
            apps_root = apps_path.resolve()
            app_candidate = apps_path / app_id
            BITOSAPI._reject_link_components(apps_path, app_candidate)
            app_root = app_candidate.resolve()
            app_root.relative_to(apps_root)
            main_name = str(info.get('main') or 'main.pyw').replace('\\', '/')
            if (not main_name or main_name.startswith('/') or re.match(r'^[A-Za-z]:', main_name)
                    or os.path.isabs(main_name) or any(part in ('..', '', '.') for part in main_name.split('/'))):
                return False, "Некорректный путь главного файла приложения"
            main_path = BITOSAPI._safe_relative_path(app_root, main_name)
            if not main_path.is_file():
                return False, "Исполняемый файл приложения отсутствует"

            env = os.environ.copy()
            project_root = str(Path(__file__).resolve().parents[2])
            existing_pythonpath = env.get("PYTHONPATH", "")
            python_entries = [entry for entry in existing_pythonpath.split(os.pathsep) if entry]
            if project_root not in python_entries:
                python_entries.insert(0, project_root)
            env["PYTHONPATH"] = os.pathsep.join(python_entries)
            env["BITOS_HOME"] = project_root
            transport = None
            api = getattr(self.bitos, "api", None)
            if api is not None and api.is_enabled():
                try:
                    transport = api.create_app_transport(app_id)
                    env.update({
                        "BITOS_BIP_APP_ID": app_id,
                        "BITOS_API_HOST": transport["host"],
                        "BITOS_API_PORT": str(transport["port"]),
                        "BITOS_API_TOKEN": transport["token"],
                        "BITOS_API_VERSION": transport["api_version"],
                    })
                    env.pop("BITOS_API_DISABLED", None)
                except Exception as api_error:
                    # The app still starts without privileges; no API token is issued.
                    env["BITOS_API_DISABLED"] = "1"
                    env.pop("BITOS_API_TOKEN", None)
                    env.pop("BITOS_API_PORT", None)
                    env.pop("BITOS_API_HOST", None)
                    env.pop("BITOS_BIP_APP_ID", None)
                    env.pop("BITOS_API_VERSION", None)
                    if getattr(getattr(self.bitos, "ui_manager", None), "logs_enabled", True):
                        try:
                            self.bitos.error_manager._log_warning("BITOS API", str(api_error))
                        except Exception:
                            pass
            else:
                env["BITOS_API_DISABLED"] = "1"
                env.pop("BITOS_API_TOKEN", None)
                env.pop("BITOS_API_PORT", None)
                env.pop("BITOS_API_HOST", None)
                env.pop("BITOS_BIP_APP_ID", None)
                env.pop("BITOS_API_VERSION", None)

            kwargs = {"cwd": str(app_root), "env": env}
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                process = subprocess.Popen([sys.executable, str(main_path)], **kwargs)
            except Exception:
                if transport and api is not None:
                    api.stop_transport_for_app(app_id)
                raise
            self.last_process = process
            if transport and api is not None:
                api.register_process(app_id, process, token=transport.get("token"))
            return True, f"Запущено {info.get('name', app_id)}"
        except (OSError, ValueError) as e:
            return False, f"Не удалось запустить приложение: {e}"

class UpdateManager:
    """Download a full repository ZIP, validate it, and apply BITOS 06V6 files only.

    User data, settings, logs, installed apps and desktop files are excluded.
    """
    ROOT_FILES = frozenset({"main.pyw", "bitos/__init__.py",
                            "bitos/system/restart.pyw", "bitos/system/Installer.pyw",
                            "bitos/system/BITOSterm.pyw"})
    MANAGED_DIRS = ("bitos/server/", "bitos/ui/", "bitos/system/Sounds/",
                    "bitos/system/Config/wallpapers/")

    def __init__(self, bitos):
        self.bitos = bitos
        self.current_version_raw = getattr(bitos, "version", "06V6")
        self.current_version = self._normalize_version(self.current_version_raw)
        self.latest_version = None
        self.latest_version_raw = None
        self.download_url = None
        self.release_notes = None
        self.update_available = False
        self.is_downloading = False
        self.is_installing = False
        self.download_progress = 0
        self.check_in_progress = False
        self.install_root = Path(__file__).resolve().parents[2]
        self.temp_dir = Path(bitos.system_paths["temp"]) / "updates"
        self.status_file = Path(bitos.system_paths["config"]) / "update_status.json"
        self.manifest_file = Path(bitos.system_paths["config"]) / "update_manifest.json"
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        self.status = self._load_status()
        self.remote_commit = None
        self.remote_files = {}
        self.pending_files = []
        self.pending_deleted = []

    @staticmethod
    def _normalize_version(version):
        value = str(version).replace("v", "").replace("V", ".").replace("_", ".").strip()
        parts = value.split(".")
        normalized = []
        for part in parts:
            try:
                normalized.append(str(int(part)))
            except ValueError:
                normalized.append(part)
        return ".".join(normalized)

    def _parse_version_parts(self, version):
        result = []
        for part in self._normalize_version(version).split("."):
            try:
                result.append(int(part))
            except ValueError:
                result.append(part)
        return result

    def _compare_versions(self, first, second):
        a, b = self._parse_version_parts(first), self._parse_version_parts(second)
        for index in range(max(len(a), len(b))):
            left = a[index] if index < len(a) else 0
            right = b[index] if index < len(b) else 0
            if isinstance(left, int) and isinstance(right, int):
                if left != right:
                    return 1 if left > right else -1
            else:
                ls, rs = str(left).lower(), str(right).lower()
                if ls != rs:
                    return 1 if ls > rs else -1
        return 0

    @classmethod
    def _is_managed_path(cls, path):
        path = str(path).replace("\\", "/").strip("/")
        if not path or path.startswith("/") or any(part in ("", ".", "..") for part in path.split("/")):
            return False
        if "/" not in path:
            return path.endswith((".py", ".pyw", ".bip"))
        if not path.startswith("bitos/"):
            return False
        parts = path.split("/")
        if len(parts) >= 3 and parts[1] == "system":
            if parts[2] in {"Apps", "DesktopFile", "Logs", "Security", "Temp"}:
                return False
            if parts[2] == "Config":
                return len(parts) >= 4 and parts[3] == "wallpapers"
        return True

    @staticmethod
    def _is_excluded_dir(relative):
        parts = str(relative).replace("\\", "/").strip("/").split("/")
        if len(parts) >= 3 and parts[:2] == ["bitos", "system"]:
            if parts[2] in {"Apps", "DesktopFile", "Logs", "Security", "Temp"}:
                return True
            if parts[2] == "Config":
                return len(parts) >= 4 and parts[3] != "wallpapers"
        return False

    @staticmethod
    def _git_blob_sha(content):
        import hashlib
        payload = content if isinstance(content, bytes) else str(content).encode("utf-8")
        header = f"blob {len(payload)}\0".encode("ascii")
        return hashlib.sha1(header + payload).hexdigest()

    def _load_json_file(self, path, default):
        try:
            value = json.loads(Path(path).read_text(encoding="utf-8"))
            return value if isinstance(value, type(default)) else default
        except (OSError, ValueError, TypeError):
            return default

    def _load_status(self):
        return self._load_json_file(self.status_file, {})

    def _save_status(self):
        self._atomic_json(self.status_file, self.status)

    @staticmethod
    def _atomic_json(path, value):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + ".tmp-" + os.urandom(6).hex())
        try:
            with temp.open("x", encoding="utf-8") as stream:
                json.dump(value, stream, indent=2, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass

    def _dispatch(self, callback, *args):
        """Dispatch UI callbacks through Tk's main event loop, never a worker thread."""
        if not callback:
            return
        manager = getattr(self.bitos, "task_manager", None)
        if manager is not None:
            try:
                manager._dispatch(callback, *args)
                return
            except Exception:
                pass
        root = getattr(self.bitos, "ui_root", None)
        if root is not None:
            try:
                if root.winfo_exists():
                    root.after(0, lambda: callback(*args))
            except Exception:
                pass

    def _fetch_public_snapshot(self, headers=None):
        """Fetch only the tiny Atom feed; never download the repository during a check."""
        headers = dict(headers or {"User-Agent": "BITOS-06V6-Updater"})
        headers.update({"Cache-Control": "no-cache", "Pragma": "no-cache"})
        feed = _github_get(
            "https://github.com/Saryanich/BITOS/commits/main.atom",
            timeout=15, headers=headers
        )
        feed.raise_for_status()
        feed_text = feed.content.decode("utf-8", errors="replace")
        match = re.search(r"Grit::Commit/([0-9a-f]{40})", feed_text, re.I)
        if match:
            return match.group(1).lower()
        hashes = re.findall(r"(?<![0-9a-f])[0-9a-f]{40}(?![0-9a-f])", feed_text, re.I)
        if not hashes:
            raise RuntimeError("GitHub не вернул SHA последнего коммита")
        return hashes[0].lower()

    def check_for_updates(self, callback=None):
        """Check the latest commit using a small Atom request only."""
        if self.check_in_progress:
            return None
        self.check_in_progress = True

        def run():
            commit = self._fetch_public_snapshot(
                headers={"User-Agent": "BITOS-06V6-Updater"}
            )
            manifest = self._load_json_file(self.manifest_file, {})
            installed_commit = str(manifest.get("commit", "")).lower() if isinstance(manifest, dict) else ""
            # A missing manifest is treated as an unverified installation. The
            # full file comparison is intentionally deferred until Download.
            available = not installed_commit or installed_commit != commit
            return commit, available

        def completed(result):
            self.check_in_progress = False
            commit, available = result
            self.remote_commit = commit
            self.remote_files = {}
            self.pending_files = []
            self.pending_deleted = []
            self.latest_version_raw = "06V6+" + commit[:7]
            self.latest_version = self.latest_version_raw
            self.download_url = commit
            self.update_available = bool(available)
            self.release_notes = (
                "Найдена новая сборка. Состав файлов будет проверен при загрузке."
                if available else "Установлена последняя проверенная сборка."
            )
            self.status.update({
                "update_available": self.update_available,
                "latest_version": self.latest_version_raw,
                "commit": commit,
                "checked_at": datetime.now().isoformat(),
            })
            self._save_status()
            self._dispatch(
                callback, self.update_available, self.latest_version_raw,
                commit, self.release_notes, None
            )

        def failed(exc):
            self.check_in_progress = False
            self._dispatch(callback, False, None, None, None, str(exc))

        manager = getattr(self.bitos, "task_manager", None)
        if manager:
            try:
                future = manager.submit(run, on_success=completed, on_error=failed)
                if future is not None:
                    return future
            except Exception:
                pass

        def worker():
            try:
                completed(run())
            except Exception as exc:
                failed(exc)

        threading.Thread(target=worker, daemon=True, name="BITOS-UpdateCheck").start()
        return True

    def download_update(self, progress_callback=None, complete_callback=None):
        """Fetch only the installed managed files from one immutable GitHub commit."""
        if not self.remote_commit or not self.update_available:
            self._dispatch(complete_callback, False, None, "Сначала проверьте наличие обновлений")
            return None
        if self.is_downloading:
            return None
        self.is_downloading = True

        def run():
            import hashlib
            from urllib.parse import quote
            from urllib.request import Request, urlopen
            from urllib.error import HTTPError

            old_manifest = self._load_json_file(self.manifest_file, {})
            old_tracked = set(old_manifest.get("tracked_files", [])) if isinstance(old_manifest, dict) else set()
            generated_suffixes = (".pyc", ".pyo", ".tmp", ".part", ".bak")
            candidates = {
                item for item in old_tracked
                if self._is_managed_path(item)
                and "__pycache__" not in Path(item).parts
                and not str(item).lower().endswith(generated_suffixes)
            }

            # Use the local managed file set as the bootstrap manifest. This
            # avoids downloading a repository-wide ZIP just to find changed files.
            for current, directories, filenames in os.walk(self.install_root):
                relative_dir = Path(current).relative_to(self.install_root).as_posix()
                directories[:] = [
                    name for name in directories
                    if name != "__pycache__"
                    and not self._is_excluded_dir(relative_dir + "/" + name)
                ]
                for filename in filenames:
                    if filename.lower().endswith(generated_suffixes):
                        continue
                    relative = (Path(current) / filename).relative_to(self.install_root).as_posix()
                    if self._is_managed_path(relative):
                        candidates.add(relative)
            for filename in self.install_root.iterdir():
                if (filename.is_file() and not filename.name.lower().endswith(generated_suffixes)
                        and self._is_managed_path(filename.name)):
                    candidates.add(filename.name)
            if len(candidates) > 5000:
                raise RuntimeError("В каталоге BITOS слишком много управляемых файлов")

            required = {
                "main.pyw", "bitos/server/updates.py", "bitos/server/bitos_api.py",
                "bitos/system/restart.pyw", "bitos/ui/windows.py",
            }
            candidates.update(required)
            archive_path = self.temp_dir / f"update_{self.remote_commit[:12]}.zip"
            checksums = {}
            git_blobs = {}
            remote_files = {}
            changed_files = []
            deleted_files = []
            headers = {
                "User-Agent": "BITOS-06V6-Updater",
                "Accept": "application/octet-stream",
            }

            session = requests.Session() if REQUESTS_AVAILABLE else None
            try:
                with zipfile.ZipFile(
                    archive_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6
                ) as package:
                    ordered = sorted(candidates)
                    for index, relative in enumerate(ordered, 1):
                        encoded_path = quote("BITOS 06V6/" + relative, safe="/")
                        url = (
                            "https://raw.githubusercontent.com/Saryanich/BITOS/"
                            + self.remote_commit + "/" + encoded_path
                        )
                        payload = None

                        if session is not None:
                            response = session.get(
                                url, headers=headers, timeout=(8, 20), stream=True
                            )
                            try:
                                if response.status_code == 404:
                                    deleted_files.append(relative)
                                    continue
                                response.raise_for_status()
                                chunks = []
                                total_size = 0
                                for chunk in response.iter_content(chunk_size=65536):
                                    if not chunk:
                                        continue
                                    total_size += len(chunk)
                                    if total_size > 64 * 1024 * 1024:
                                        raise RuntimeError(
                                            f"Слишком большой файл обновления: {relative}"
                                        )
                                    chunks.append(chunk)
                                payload = b"".join(chunks)
                            finally:
                                response.close()
                        else:
                            request = Request(url, headers=headers, method="GET")
                            try:
                                with urlopen(request, timeout=20) as response:
                                    payload = response.read(64 * 1024 * 1024 + 1)
                            except HTTPError as exc:
                                if exc.code == 404:
                                    deleted_files.append(relative)
                                    continue
                                raise
                            if len(payload) > 64 * 1024 * 1024:
                                raise RuntimeError(
                                    f"Слишком большой файл обновления: {relative}"
                                )

                        if payload is None:
                            raise RuntimeError(f"Не удалось получить файл: {relative}")
                        blob = self._git_blob_sha(payload)
                        remote_files[relative] = blob

                        if relative.lower().endswith((".py", ".pyw")):
                            try:
                                compile(payload, relative, "exec")
                            except (SyntaxError, UnicodeError) as exc:
                                raise RuntimeError(
                                    f"Синтаксическая ошибка в {relative}: {exc}"
                                ) from exc

                        local_path = self.install_root / relative
                        if local_path.is_symlink():
                            raise RuntimeError(
                                f"Обновление остановлено: символическая ссылка {relative}"
                            )
                        try:
                            local_blob = (
                                self._git_blob_sha(local_path.read_bytes())
                                if local_path.is_file() else None
                            )
                        except OSError:
                            local_blob = None

                        if local_blob != blob:
                            changed_files.append(relative)
                            checksums[relative] = hashlib.sha256(payload).hexdigest()
                            git_blobs[relative] = blob
                            package.writestr("payload/" + relative, payload)

                        self.download_progress = int(index * 90 / max(1, len(ordered)))
                        self._dispatch(
                            progress_callback, self.download_progress,
                            f"Получение файлов BITOS 06V6: {index}/{len(ordered)}"
                        )

                    missing = sorted(required - set(remote_files))
                    if missing:
                        raise RuntimeError(
                            "В GitHub отсутствуют обязательные файлы BITOS: "
                            + ", ".join(missing)
                        )

                    deleted = sorted(set(deleted_files))
                    tracked_files = sorted(set(remote_files))
                    manifest = {
                        "schema": 1,
                        "commit": self.remote_commit,
                        "version": self.latest_version_raw,
                        "files": checksums,
                        "git_blobs": git_blobs,
                        "deleted": deleted,
                        "tracked_files": tracked_files,
                    }
                    package.writestr(
                        "manifest.json",
                        json.dumps(manifest, ensure_ascii=False, indent=2)
                    )
            finally:
                if session is not None:
                    session.close()

            with zipfile.ZipFile(archive_path, "r") as check:
                bad_member = check.testzip()
                if bad_member:
                    raise RuntimeError(f"Пакет обновления повреждён: {bad_member}")
                if check.namelist().count("manifest.json") != 1:
                    raise RuntimeError("В пакете отсутствует единственный манифест обновления")

            self.remote_files = remote_files
            self.pending_files = sorted(changed_files)
            self.pending_deleted = sorted(deleted_files)
            self.package_path = str(archive_path)
            return str(archive_path)

        def completed(path):
            self.is_downloading = False
            self.download_progress = 100
            self._dispatch(progress_callback, 100, "Пакет обновления проверен")
            self._dispatch(complete_callback, True, path, None)

        def failed(exc):
            self.is_downloading = False
            self._dispatch(complete_callback, False, None, str(exc))

        manager = getattr(self.bitos, "task_manager", None)
        if manager:
            try:
                future = manager.submit(run, on_success=completed, on_error=failed)
                if future is not None:
                    return future
            except Exception:
                pass

        def worker():
            try:
                completed(run())
            except Exception as exc:
                failed(exc)

        threading.Thread(target=worker, daemon=True, name="BITOS-UpdateDownload").start()
        return True

    def install_update(self, archive_path=None):
        """Start the isolated updater; it applies files after BITOS exits."""
        archive_path = str(archive_path or getattr(self, "package_path", "") or "")
        if not archive_path or not os.path.isfile(archive_path):
            raise FileNotFoundError("Пакет обновления не найден")
        restart_script = Path(self.bitos.system_paths["root"]) / "restart.pyw"
        if not restart_script.is_file():
            raise FileNotFoundError("Установщик обновления restart.pyw не найден")
        self.is_installing = True
        subprocess.Popen(
            [sys.executable, str(restart_script), "--apply", archive_path, str(os.getpid())],
            cwd=str(self.install_root),
            close_fds=True,
        )
        shutdown = getattr(self.bitos, "_shutdown_callback", None)
        if callable(shutdown):
            shutdown()
            return True
        raise SystemExit(0)


def _rollback_update_backup(install_root, backup_dir):
    """Restore the exact pre-update state recorded by restart.pyw."""
    root = Path(install_root).resolve()
    backup = Path(backup_dir).resolve()
    temp_root = (root / "bitos" / "system" / "Temp" / "updates").resolve()
    try:
        backup.relative_to(temp_root)
    except ValueError:
        raise RuntimeError("Недопустимый путь резервной копии обновления")
    index_file = backup / "backup_index.json"
    index = json.loads(index_file.read_text(encoding="utf-8"))
    items = index.get("items", [])
    if not isinstance(items, list):
        raise RuntimeError("Повреждён индекс резервной копии")
    restored = set()
    for item in reversed(items):
        relative = str(item.get("path", ""))
        if not UpdateManager._is_managed_path(relative):
            raise RuntimeError("Повреждён индекс резервной копии")
        restored.add(relative)
        target = root / relative
        saved = backup / "files" / relative
        if item.get("existed"):
            if not saved.is_file():
                raise RuntimeError(f"Файл резервной копии отсутствует: {relative}")
            target.parent.mkdir(parents=True, exist_ok=True)
            temp = target.with_name(target.name + ".rollback-" + os.urandom(5).hex())
            shutil.copy2(saved, temp)
            os.replace(temp, target)
        else:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
    package_root = root / "bitos"
    if package_root.is_dir() and not package_root.is_symlink():
        for current, directories, filenames in os.walk(package_root):
            relative_dir = Path(current).relative_to(root).as_posix()
            directories[:] = [
                name for name in directories
                if not UpdateManager._is_excluded_dir(relative_dir + "/" + name)
            ]
            for filename in filenames:
                candidate = Path(current) / filename
                relative = candidate.relative_to(root).as_posix()
                if UpdateManager._is_managed_path(relative) and relative not in restored:
                    try:
                        candidate.unlink()
                    except OSError:
                        pass
    for candidate in root.iterdir():
        if candidate.is_file() and UpdateManager._is_managed_path(candidate.name) and candidate.name not in restored:
            try:
                candidate.unlink()
            except OSError:
                pass


def check_boot_guard(install_root):
    """Count failed post-update starts and roll back after three attempts."""
    root = Path(install_root).resolve()
    config = root / "bitos" / "system" / "Config"
    guard_file = config / "update_boot_guard.json"
    if not guard_file.is_file():
        return None
    try:
        guard = json.loads(guard_file.read_text(encoding="utf-8"))
        attempts = int(guard.get("attempts", 0)) + 1
        guard["attempts"] = attempts
        if attempts >= 3:
            _rollback_update_backup(root, guard["backup_dir"])
            guard_file.unlink(missing_ok=True)
            return "После обновления обнаружены повторные ошибки запуска. BITOS восстановлен из резервной копии."
        UpdateManager._atomic_json(guard_file, guard)
        return None
    except Exception as exc:
        try:
            guard_file.rename(guard_file.with_suffix(".corrupt"))
        except OSError:
            pass
        return f"Не удалось проверить защиту обновления: {exc}"


def mark_boot_success(install_root):
    """Clear the pending boot guard after the desktop remains stable."""
    root = Path(install_root).resolve()
    guard_file = root / "bitos" / "system" / "Config" / "update_boot_guard.json"
    try:
        guard_file.unlink(missing_ok=True)
        return True
    except OSError:
        return False
