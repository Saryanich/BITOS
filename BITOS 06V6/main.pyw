# -*- coding: utf-8 -*-
"""BITOS 06V6 launcher."""
from __future__ import annotations

import json
import os
import shutil
import sys
import traceback
from pathlib import Path

PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
if PACKAGE_DIR not in sys.path:
    sys.path.insert(0, PACKAGE_DIR)

# Bootstrap rollback is intentionally self-contained: it must still work
# when the updated BITOS modules cannot be imported.
def _managed_path(relative: str) -> bool:
    relative = str(relative).replace("\\", "/").strip("/")
    if not relative or relative.startswith("/") or any(part in ("", ".", "..") for part in relative.split("/")):
        return False
    if "/" not in relative:
        return relative.endswith((".py", ".pyw", ".bip"))
    if not relative.startswith("bitos/"):
        return False
    parts = relative.split("/")
    if len(parts) >= 3 and parts[1] == "system":
        if parts[2] in {"Apps", "DesktopFile", "Logs", "Security", "Temp"}:
            return False
        if parts[2] == "Config":
            return len(parts) >= 4 and parts[3] == "wallpapers"
    return True


def _excluded_dir(relative: str) -> bool:
    parts = str(relative).replace("\\", "/").strip("/").split("/")
    if len(parts) >= 3 and parts[:2] == ["bitos", "system"]:
        if parts[2] in {"Apps", "DesktopFile", "Logs", "Security", "Temp"}:
            return True
        if parts[2] == "Config":
            return len(parts) >= 4 and parts[3] != "wallpapers"
    return False


def _managed_files(root: Path):
    found = set()
    package_root = root / "bitos"
    if package_root.is_dir() and not package_root.is_symlink():
        for current, directories, filenames in os.walk(package_root):
            relative_dir = Path(current).relative_to(root).as_posix()
            directories[:] = [name for name in directories
                              if not _excluded_dir(relative_dir + "/" + name)]
            for filename in filenames:
                item = Path(current) / filename
                relative = item.relative_to(root).as_posix()
                if _managed_path(relative) and not item.is_symlink():
                    found.add(relative)
    for item in root.iterdir():
        if item.is_file() and _managed_path(item.name) and not item.is_symlink():
            found.add(item.name)
    return found


def _check_update_boot_guard(root_path: str):
    root = Path(root_path).resolve()
    guard_file = root / "bitos" / "system" / "Config" / "update_boot_guard.json"
    if not guard_file.is_file():
        return
    try:
        guard = json.loads(guard_file.read_text(encoding="utf-8"))
        attempts = int(guard.get("attempts", 0)) + 1
        if attempts < 3:
            guard["attempts"] = attempts
            temp = guard_file.with_name(guard_file.name + ".tmp")
            temp.write_text(json.dumps(guard, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temp, guard_file)
            return
        temp_root = (root / "bitos" / "system" / "Temp" / "updates").resolve()
        backup = Path(guard["backup_dir"]).resolve()
        backup.relative_to(temp_root)
        index = json.loads((backup / "backup_index.json").read_text(encoding="utf-8"))
        restored = set()
        for item in index.get("items", []):
            relative = str(item.get("path", "")).replace("\\", "/")
            if not _managed_path(relative):
                raise RuntimeError("Некорректный индекс резервной копии")
            restored.add(relative)
            saved = backup / "files" / relative
            target = root / relative
            if not saved.is_file():
                raise RuntimeError("Отсутствует файл резервной копии: " + relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            temp = target.with_name(target.name + ".rollback-" + os.urandom(5).hex())
            shutil.copy2(saved, temp)
            os.replace(temp, target)
        for relative in _managed_files(root) - restored:
            target = root / relative
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
        guard_file.unlink(missing_ok=True)
    except Exception:
        try:
            guard_file.rename(guard_file.with_suffix(".corrupt"))
        except OSError:
            pass


_check_update_boot_guard(PACKAGE_DIR)


def main() -> int:
    try:
        from bitos.server.core import BITOS
        BITOS().run()
        return 0
    except Exception:
        details = traceback.format_exc()
        try:
            log_dir = os.path.join(PACKAGE_DIR, "bitos", "system", "Logs")
            os.makedirs(log_dir, exist_ok=True)
            with open(os.path.join(log_dir, "startup_error.log"), "a", encoding="utf-8") as stream:
                stream.write(details + "\n")
        except Exception:
            pass
        try:
            import tkinter.messagebox as messagebox
            messagebox.showerror("BITOS — ошибка запуска", details)
        except Exception:
            print(details, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
