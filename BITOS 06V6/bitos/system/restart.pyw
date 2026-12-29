# -*- coding: utf-8 -*-
"""Safe BITOS 06V6 updater helper. Runs after the main UI process exits."""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path


INSTALL_ROOT = Path(__file__).resolve().parents[2]
SYSTEM_ROOT = INSTALL_ROOT / "bitos" / "system"
TEMP_ROOT = SYSTEM_ROOT / "Temp" / "updates"
CONFIG_ROOT = SYSTEM_ROOT / "Config"
MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
MAX_FILES = 5000
ROOT_FILES = {
    "main.pyw", "bitos/__init__.py", "bitos/system/restart.pyw",
    "bitos/system/Installer.pyw", "bitos/system/BITOSterm.pyw",
}
MANAGED_DIRS = (
    "bitos/server/", "bitos/ui/", "bitos/system/Sounds/",
    "bitos/system/Config/wallpapers/",
)


def git_blob_sha(payload: bytes) -> str:
    """Return Git's SHA-1 for a blob, including its NUL-terminated header."""
    header = f"blob {len(payload)}\\0".encode("ascii")
    return hashlib.sha1(header + payload).hexdigest()


def is_managed(path: str) -> bool:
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


def is_excluded_dir(relative: str) -> bool:
    parts = str(relative).replace("\\", "/").strip("/").split("/")
    if len(parts) >= 3 and parts[:2] == ["bitos", "system"]:
        if parts[2] in {"Apps", "DesktopFile", "Logs", "Security", "Temp"}:
            return True
        if parts[2] == "Config":
            return len(parts) >= 4 and parts[3] != "wallpapers"
    return False


def safe_target(relative: str) -> Path:
    relative = str(relative).replace("\\", "/")
    if not is_managed(relative):
        raise RuntimeError("Обновление содержит запрещённый путь: " + str(relative))
    target = INSTALL_ROOT / relative
    current = INSTALL_ROOT
    for part in Path(relative).parts:
        current = current / part
        if current.is_symlink():
            raise RuntimeError("Обнаружена символическая ссылка в пути обновления")
    target.resolve().relative_to(INSTALL_ROOT.resolve())
    return target


def atomic_write(path: Path, payload: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".bitos-update-" + os.urandom(6).hex())
    try:
        with temp.open("xb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def wait_for_parent(pid: int):
    if pid <= 0:
        return
    if os.name == "nt":
        handle = ctypes.windll.kernel32.OpenProcess(0x00100000, False, pid)
        if handle:
            try:
                ctypes.windll.kernel32.WaitForSingleObject(handle, 30000)
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        time.sleep(0.5)
        return
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(0.25)


def managed_files():
    found = set()
    package_root = INSTALL_ROOT / "bitos"
    if package_root.is_dir() and not package_root.is_symlink():
        for current, directories, filenames in os.walk(package_root):
            relative_dir = Path(current).relative_to(INSTALL_ROOT).as_posix()
            directories[:] = [name for name in directories
                              if not is_excluded_dir(relative_dir + "/" + name)]
            for filename in filenames:
                candidate = Path(current) / filename
                relative = candidate.relative_to(INSTALL_ROOT).as_posix()
                if is_managed(relative) and not candidate.is_symlink():
                    found.add(relative)
    for candidate in INSTALL_ROOT.iterdir():
        if candidate.is_file() and is_managed(candidate.name) and not candidate.is_symlink():
            found.add(candidate.name)
    return sorted(found)


def create_backup():
    TEMP_ROOT.mkdir(parents=True, exist_ok=True)
    backup_dir = TEMP_ROOT / ("rollback_" + time.strftime("%Y%m%d_%H%M%S") + "_" + os.urandom(3).hex())
    files_dir = backup_dir / "files"
    files_dir.mkdir(parents=True)
    items = []
    for relative in managed_files():
        source = safe_target(relative)
        saved = files_dir / relative
        saved.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, saved)
        items.append({"path": relative, "existed": True})
    index = {"schema": 1, "created_at": time.time(), "items": items}
    (backup_dir / "backup_index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return backup_dir, set(managed_files())


def rollback(backup_dir: Path, before: set[str]):
    files_dir = backup_dir / "files"
    for relative in sorted(before):
        target = safe_target(relative)
        saved = files_dir / relative
        if not saved.is_file():
            raise RuntimeError("Не найдена резервная копия: " + relative)
        atomic_write(target, saved.read_bytes())
        try:
            shutil.copystat(saved, target)
        except OSError:
            pass
    for relative in set(managed_files()) - before:
        target = safe_target(relative)
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass


def apply_archive(archive_path: Path):
    if not archive_path.is_file():
        raise FileNotFoundError("Архив обновления не найден")
    if archive_path.stat().st_size > MAX_ARCHIVE_BYTES:
        raise RuntimeError("Архив обновления превышает допустимый размер")
    with zipfile.ZipFile(archive_path, "r") as archive:
        if len(archive.infolist()) > MAX_FILES:
            raise RuntimeError("Слишком много файлов в архиве")
        if archive.testzip():
            raise RuntimeError("ZIP-архив повреждён")
        manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
        if manifest.get("schema") != 1 or not isinstance(manifest.get("files"), dict):
            raise RuntimeError("Неподдерживаемый манифест обновления")
        total = sum(item.file_size for item in archive.infolist())
        if total > MAX_ARCHIVE_BYTES:
            raise RuntimeError("Распакованный пакет превышает допустимый размер")
        updates = {}
        git_blobs = manifest.get("git_blobs", {})
        if not isinstance(git_blobs, dict):
            raise RuntimeError("Некорректная Git blob checksum map")
        for relative, expected_sha in manifest["files"].items():
            target = safe_target(relative)
            member = "payload/" + relative
            try:
                info = archive.getinfo(member)
            except KeyError:
                raise RuntimeError("В архиве отсутствует файл: " + relative)
            if info.is_dir() or (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise RuntimeError("Ссылки и каталоги в payload запрещены")
            payload = archive.read(member)
            if hashlib.sha256(payload).hexdigest() != expected_sha:
                raise RuntimeError("SHA-256 не совпал: " + relative)
            if git_blob_sha(payload) != git_blobs.get(relative):
            if hashlib.sha1(git_header + payload).hexdigest() != git_blobs.get(relative):
                raise RuntimeError("Git blob SHA не совпал: " + relative)
            if relative.lower().endswith((".py", ".pyw")):
                try:
                    compile(payload, relative, "exec")
                except (SyntaxError, UnicodeError) as exc:
                    raise RuntimeError("Синтаксическая ошибка в файле обновления " + relative) from exc
            updates[relative] = (target, payload)
        deleted = manifest.get("deleted", [])
        if not isinstance(deleted, list) or any(not is_managed(item) for item in deleted):
            raise RuntimeError("Некорректный список удаляемых файлов")

    backup_dir, before = create_backup()
    previous_manifest = CONFIG_ROOT / "update_manifest.json"
    previous_manifest_bytes = previous_manifest.read_bytes() if previous_manifest.is_file() else None
    guard_file = CONFIG_ROOT / "update_boot_guard.json"
    try:
        CONFIG_ROOT.mkdir(parents=True, exist_ok=True)
        guard = {
            "schema": 1, "attempts": 0, "backup_dir": str(backup_dir),
            "commit": str(manifest.get("commit", "")), "created_at": time.time(),
        }
        # The guard is durable before the first program file is replaced.
        atomic_write(
            guard_file,
            json.dumps(guard, ensure_ascii=False, indent=2).encode("utf-8"),
        )
        for relative, (target, payload) in updates.items():
            atomic_write(target, payload)
        for relative in deleted:
            target = safe_target(relative)
            if target.is_file():
                target.unlink()
        tracked = manifest.get("tracked_files", [])
        if not isinstance(tracked, list) or any(not is_managed(item) for item in tracked):
            raise RuntimeError("Некорректный список файлов манифеста")
        atomic_write(
            previous_manifest,
            json.dumps({
                "schema": 1, "commit": str(manifest.get("commit", "")),
                "tracked_files": sorted(set(tracked)),
            }, ensure_ascii=False, indent=2).encode("utf-8"),
        )
    except Exception:
        rollback(backup_dir, before)
        try:
            guard_file.unlink(missing_ok=True)
            if previous_manifest_bytes is None:
                previous_manifest.unlink(missing_ok=True)
            else:
                atomic_write(previous_manifest, previous_manifest_bytes)
        except OSError:
            pass
        raise
    return backup_dir


def main():
    if len(sys.argv) < 4 or sys.argv[1] != "--apply":
        raise RuntimeError("Использование: restart.pyw --apply <archive.zip> <parent_pid>")
    archive_path = Path(sys.argv[2]).resolve()
    parent_pid = int(sys.argv[3])
    wait_for_parent(parent_pid)
    backup_dir = apply_archive(archive_path)
    launcher = INSTALL_ROOT / "main.pyw"
    if not launcher.is_file():
        raise RuntimeError("Не найден стартер BITOS 06V6")
    try:
        subprocess.Popen([sys.executable, str(launcher)], cwd=str(INSTALL_ROOT), close_fds=True)
    except Exception:
        index = json.loads((backup_dir / "backup_index.json").read_text(encoding="utf-8"))
        before = {item["path"] for item in index.get("items", [])}
        rollback(backup_dir, before)
        raise


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        try:
            log_dir = SYSTEM_ROOT / "Logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            with (log_dir / "update_error.log").open("a", encoding="utf-8") as stream:
                stream.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {exc!r}\n")
        except Exception:
            pass
        raise
