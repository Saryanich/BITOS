import os
import sys
import json
import time
import math
import shutil
import platform
import subprocess
import threading
from datetime import datetime
import tkinter as tk
from tkinter import messagebox

try:
    import winsound
    WINSOUND_AVAILABLE = True
except ImportError:
    WINSOUND_AVAILABLE = False

try:
    from PIL import Image, ImageTk
    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False

try:
    from screeninfo import get_monitors
    SCREENINFO_AVAILABLE = True
except ImportError:
    SCREENINFO_AVAILABLE = False

from bitos.ui.manager import UIManager
from bitos.server.security import SecurityManager, InputBlocker
from bitos.server.errors import init_error_manager, ErrorManager
from bitos.server.autosafe import AutoSafe
from bitos.server.tests import run_all_tests
from bitos.server.sounds import SoundManager
from bitos.server.workers import BackgroundTaskManager
from bitos.server.monitor import SystemMonitor
from bitos.server.bitos_api import BITOSAPI

def shutdown_windows():
    """Реальное выключение компьютера"""
    if platform.system() == "Windows":
        try:
            subprocess.run(["shutdown", "/s", "/t", "1", "/f"], shell=True)
        except Exception:
            try:
                os.system("shutdown /s /t 1 /f")
            except Exception:
                messagebox.showerror("Ошибка", "Не удалось выключить компьютер")

def restart_windows():
    """Реальная перезагрузка компьютера"""
    if platform.system() == "Windows":
        try:
            subprocess.run(["shutdown", "/r", "/t", "1", "/f"], shell=True)
        except Exception:
            try:
                os.system("shutdown /r /t 1 /f")
            except Exception:
                messagebox.showerror("Ошибка", "Не удалось перезагрузить компьютер")

class WallpaperManager:
    """Cross-install wallpaper manager with portable paths and quality profiles."""
    THEME_WALLPAPERS = {
        "Базовая": "buinw1.png",
        "Техно": "buinw2.png",
        "Эко": "buinw3.png",
        "Космо": "buinw4.png",
    }

    def __init__(self, bitos):
        self.bitos = bitos
        self.wallpaper_path = None
        self.wallpaper_style = "fill"
        self.wallpaper_dir = os.path.join(bitos.system_paths["config"], "wallpapers")
        self._photo_cache = {}
        os.makedirs(self.wallpaper_dir, exist_ok=True)
        self.load_config()

    def _theme_name(self):
        path = os.path.join(self.bitos.system_paths["config"], "theme.cfg")
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f).get("theme", "Базовая")
        except Exception:
            return "Базовая"

    def _bundled_wallpaper(self, theme_name=None):
        name = self.THEME_WALLPAPERS.get(theme_name or self._theme_name(), "buinw1.png")
        candidate = os.path.join(self.wallpaper_dir, name)
        if os.path.isfile(candidate):
            return candidate
        try:
            files = sorted(os.listdir(self.wallpaper_dir))
            for item in files:
                if item.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".bmp")):
                    return os.path.join(self.wallpaper_dir, item)
        except Exception:
            pass
        return None

    def _resolve_saved_path(self, saved):
        if not saved:
            return None
        raw = os.path.expandvars(os.path.expanduser(str(saved)))
        if os.path.isfile(raw):
            return os.path.abspath(raw)
        # Earlier builds persisted paths from another Windows user's PC.
        basename = os.path.basename(raw.replace("\\", "/"))
        if basename:
            local = os.path.join(self.wallpaper_dir, basename)
            if os.path.isfile(local):
                return local
        return self._bundled_wallpaper()

    def load_config(self):
        cfg = os.path.join(self.bitos.system_paths["config"], "wallpaper.json")
        if os.path.isfile(cfg):
            try:
                with open(cfg, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.wallpaper_style = data.get("style", "fill")
                if self.wallpaper_style not in ("fill", "fit", "stretch", "tile", "center"):
                    self.wallpaper_style = "fill"
                saved_path = data.get("path")
                resolved = self._resolve_saved_path(saved_path)
                self.wallpaper_path = resolved
                if saved_path and resolved and os.path.abspath(str(saved_path)) != os.path.abspath(resolved):
                    self.save_config()
            except Exception:
                self.wallpaper_path = self._bundled_wallpaper()
        else:
            self.wallpaper_path = self._bundled_wallpaper()
            self.save_config()

    def save_config(self):
        cfg = os.path.join(self.bitos.system_paths["config"], "wallpaper.json")
        try:
            # All selected wallpapers are copied into this package folder.
            # Save only their filename so the config survives moving BITOS
            # to another drive, user profile, or computer.
            saved_path = os.path.basename(self.wallpaper_path) if self.wallpaper_path else None
            with open(cfg, "w", encoding="utf-8") as f:
                json.dump({"path": saved_path, "style": self.wallpaper_style}, f, indent=4, ensure_ascii=False)
        except Exception as exc:
            if getattr(self.bitos.ui_manager, "logs_enabled", True):
                self.bitos.error_manager._log_warning("WallpaperManager", str(exc))

    def set_wallpaper(self, img_path, style=None):
        if not img_path or not os.path.isfile(img_path):
            return False, "Файл обоев не найден"
        ext = os.path.splitext(img_path)[1].lower()
        if ext not in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
            return False, "Поддерживаются PNG, JPG, JPEG, WEBP и BMP"
        try:
            name = f"wallpaper_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}{ext}"
            dst = os.path.join(self.wallpaper_dir, name)
            shutil.copy2(img_path, dst)
            self.wallpaper_path = dst
            if style in ("fill", "fit", "stretch", "tile", "center"):
                self.wallpaper_style = style
            self._photo_cache.clear()
            self.save_config()
            if hasattr(self.bitos, "security"):
                self.bitos.security.log_audit(f"WALLPAPER_CHANGED: {name}")
            return True, dst
        except Exception as exc:
            return False, str(exc)

    def set_builtin(self, theme_name):
        path = self._bundled_wallpaper(theme_name)
        if not path:
            return False, "Встроенные обои не найдены"
        self.wallpaper_path = path
        self.wallpaper_style = "fill"
        self._photo_cache.clear()
        self.save_config()
        return True, path

    def remove_wallpaper(self):
        self.wallpaper_path = None
        self._photo_cache.clear()
        self.save_config()

    def get_wallpaper(self):
        return self.wallpaper_path

    def draw_on_canvas(self, canvas, width, height):
        ui = self.bitos.ui_manager
        if not ui.wallpaper_enabled or not self.wallpaper_path or not os.path.isfile(self.wallpaper_path):
            return False
        if not PIL_AVAILABLE:
            # Tk 8.6 can load PNG without Pillow. Keep a native fallback so
            # bundled desktop backgrounds still work on a clean Python install.
            try:
                photo = tk.PhotoImage(file=self.wallpaper_path)
                scale = 2 if ui.optimization_level == 50 else 1
                if scale > 1:
                    photo = photo.subsample(scale, scale)
                key = (self.wallpaper_path, os.path.getmtime(self.wallpaper_path),
                       int(width), int(height), "tk-native", scale)
                self._photo_cache = {key: photo}
                canvas.delete("wallpaper")
                canvas.create_image(0, 0, image=photo, anchor="nw", tags="wallpaper")
                canvas.wallpaper_image = photo
                canvas.tag_lower("wallpaper")
                return True
            except Exception:
                return False
        try:
            target_w, target_h = max(1, int(width)), max(1, int(height))
            scale = ui.wallpaper_scale
            work_w = max(1, int(target_w * scale))
            work_h = max(1, int(target_h * scale))
            stat = os.stat(self.wallpaper_path)
            key = (self.wallpaper_path, stat.st_mtime_ns, target_w, target_h, self.wallpaper_style, scale)
            photo = self._photo_cache.get(key)
            if photo is None:
                with Image.open(self.wallpaper_path) as source:
                    img = source.convert("RGB")
                style = self.wallpaper_style
                resampling = getattr(Image, "Resampling", Image).LANCZOS
                if style == "fit":
                    img.thumbnail((work_w, work_h), resampling)
                    canvas_img = Image.new("RGB", (work_w, work_h), self.bitos.ui_manager.get_colors().get("canvas_bg", "#1A1A1A"))
                    x = (work_w - img.width) // 2
                    y = (work_h - img.height) // 2
                    canvas_img.paste(img, (x, y))
                    img = canvas_img
                elif style == "center":
                    canvas_img = Image.new("RGB", (work_w, work_h), self.bitos.ui_manager.get_colors().get("canvas_bg", "#1A1A1A"))
                    x = (work_w - img.width) // 2
                    y = (work_h - img.height) // 2
                    canvas_img.paste(img, (x, y))
                    img = canvas_img
                elif style == "tile":
                    tile = img.copy()
                    canvas_img = Image.new("RGB", (work_w, work_h), "#000000")
                    for yy in range(0, work_h, max(1, tile.height)):
                        for xx in range(0, work_w, max(1, tile.width)):
                            canvas_img.paste(tile, (xx, yy))
                    img = canvas_img
                elif style == "fill":
                    ratio = max(work_w / max(1, img.width), work_h / max(1, img.height))
                    nw, nh = int(img.width * ratio), int(img.height * ratio)
                    img = img.resize((nw, nh), resampling)
                    left, top = (nw - work_w) // 2, (nh - work_h) // 2
                    img = img.crop((left, top, left + work_w, top + work_h))
                else:
                    img = img.resize((work_w, work_h), resampling)
                if (work_w, work_h) != (target_w, target_h):
                    img = img.resize((target_w, target_h), resampling)
                photo = ImageTk.PhotoImage(img)
                self._photo_cache = {key: photo}
            canvas.delete("wallpaper")
            canvas.create_image(0, 0, image=photo, anchor="nw", tags="wallpaper")
            canvas.wallpaper_image = photo
            canvas.tag_lower("wallpaper")
            return True
        except Exception as exc:
            if getattr(ui, "logs_enabled", True) and hasattr(self.bitos, "error_manager"):
                self.bitos.error_manager._log_warning("Wallpaper.draw", str(exc))
            return False

class NotificationCenter:
    """Центр уведомлений Windows 10 Action Center"""
    def __init__(self, parent, bitos):
        self.parent = parent
        self.bitos = bitos
        self.notifications = []
        self.active_popups = []
        self.sound_enabled = bool(getattr(bitos, "sound_enabled", True))
        self.history_file = os.path.join(bitos.system_paths["config"], "notifications.json")
        self.load_history()

    def load_history(self):
        if os.path.exists(self.history_file):
            try:
                with open(self.history_file, 'r', encoding='utf-8') as f:
                    self.notifications = json.load(f)
            except Exception:
                self.notifications = []

    def save_history(self):
        # The 100% survival profile deliberately avoids notification-disk writes.
        if self.bitos and not self.bitos.ui_manager.logs_enabled:
            return
        try:
            with open(self.history_file, 'w', encoding='utf-8') as f:
                json.dump(self.notifications[-40:], f, indent=4, ensure_ascii=False)
        except Exception:
            pass

    def add_notification(self, title, message, icon="🔔", category="system", duration=4000, play_sound=True):
        notif = {
            'id': len(self.notifications) + 1,
            'title': title,
            'message': message,
            'icon': icon,
            'category': category,
            'timestamp': datetime.now().isoformat(),
            'read': False
        }
        self.notifications.append(notif)
        self.save_history()
        if play_sound and self.bitos and self.sound_enabled:
            self.bitos.play_sound("notification")
        if self.bitos.ui_manager.notification_popups_enabled:
            self.show_flat_toast(notif, duration if self.bitos.ui_manager.optimization_level == 0 else 1200)

    def show_flat_toast(self, notif, duration=4000):
        try:
            popup = tk.Toplevel(self.parent)
            popup.overrideredirect(True)
            popup.attributes('-topmost', True)
            w, h = 330, 80
            sw = popup.winfo_screenwidth()
            sh = popup.winfo_screenheight()
            
            y_offset = len(self.active_popups) * 90
            x = sw - w - 16
            y = sh - h - 56 - y_offset
            popup.geometry(f"{w}x{h}+{x}+{y}")
            popup.configure(bg='#1F1F1F')
            
            frame = tk.Frame(popup, bg='#252525', bd=1, relief=tk.SOLID)
            frame.pack(fill=tk.BOTH, expand=True)
            
            bar = tk.Frame(frame, bg='#252525')
            bar.pack(fill=tk.X, padx=10, pady=(6, 2))
            
            tk.Label(bar, text=f"{notif['icon']} {notif['title']}", bg='#252525', fg='#0078D4',
                     font=('Segoe UI', 9, 'bold')).pack(side=tk.LEFT)
            
            close_lbl = tk.Label(bar, text="✕", bg='#252525', fg='#A0A0A0', cursor='hand2')
            close_lbl.pack(side=tk.RIGHT)
            close_lbl.bind('<Button-1>', lambda e: self._close_toast(popup))
            
            tk.Label(frame, text=notif['message'][:80], bg='#252525', fg='#E0E0E0',
                     font=('Segoe UI', 9), wraplength=300, justify='left').pack(anchor='w', padx=10, pady=4)
            
            self.active_popups.append(popup)
            popup.after(duration, lambda: self._close_toast(popup))
        except Exception:
            pass

    def _close_toast(self, popup):
        if popup in self.active_popups:
            self.active_popups.remove(popup)
        try:
            popup.destroy()
        except Exception:
            pass

class MultiMonitorManager:
    """
    Менеджер дополнительных мониторов.
    Поддерживает режимы 'clock' (часы) и 'black' (черный экран).
    Работает на экране загрузки, входа и на рабочем столе.
    """
    def __init__(self, bitos):
        self.bitos = bitos
        self.windows = []
        self.is_running = True

    def _create_extra_desktops(self):
        """Создает экраны на всех дополнительных мониторах согласно настройкам"""
        self.stop()
        if not SCREENINFO_AVAILABLE:
            if hasattr(self.bitos, 'error_manager'):
                self.bitos.error_manager._log_warning("MultiMonitorManager", "screeninfo не установлен")
            return
        try:
            monitors = get_monitors()
            if len(monitors) <= 1:
                return
            mode = self.bitos.ui_manager.second_screen_mode
            primary = next((m for m in monitors if getattr(m, "is_primary", False)), monitors[0])
            for m in monitors:
                if m is primary or (m.x == primary.x and m.y == primary.y):
                    continue
                self._spawn_screen(m, mode)
        except Exception as e:
            if hasattr(self.bitos, 'error_manager'):
                self.bitos.error_manager._log_error("MultiMonitorManager", str(e))

    def _spawn_screen(self, monitor, mode):
        """Создание окна на конкретном мониторе"""
        parent = getattr(self.bitos, "ui_root", None)
        if parent is None:
            # Не создаём неявный Tk root: дополнительные экраны запускаются
            # после появления основного окна BITOS.
            return
        try:
            top = tk.Toplevel(parent)
            top.withdraw()
            top.overrideredirect(True)
            top.geometry(f"{int(monitor.width)}x{int(monitor.height)}+{int(monitor.x)}+{int(monitor.y)}")
            top.configure(bg='#000000')
            top.attributes('-topmost', True)
            top.deiconify()
            top.lift()
            # Не оставляем окно поверх остальных приложений после первого показа.
            top.after(250, lambda w=top: w.attributes('-topmost', False) if w.winfo_exists() else None)
        except Exception as e:
            if hasattr(self.bitos, 'error_manager'):
                self.bitos.error_manager._log_error("MultiMonitorManager.spawn", str(e))
            return
        
        if mode == "clock":
            container = tk.Frame(top, bg='#000000')
            container.place(relx=0.5, rely=0.5, anchor=tk.CENTER)
            
            time_lbl = tk.Label(container, text="", font=('Segoe UI', 72, 'bold'), fg='#FFFFFF', bg='#000000')
            time_lbl.pack()
            
            date_lbl = tk.Label(container, text="", font=('Segoe UI', 20), fg='#0078D4', bg='#000000')
            date_lbl.pack(pady=10)
            
            def update():
                if top.winfo_exists():
                    now = datetime.now()
                    time_lbl.config(text=now.strftime("%H:%M:%S"))
                    date_lbl.config(text=now.strftime("%d %B %Y, %A"))
                    interval = self.bitos.ui_manager.clock_interval_ms
                    if interval is not None:
                        top.after(interval, update)
            update()
            
        self.windows.append(top)

    def restart_all_screens(self):
        """Мгновенный перезапуск экранов при смене настроек"""
        self._create_extra_desktops()

    def show_all_desktops(self):
        self._create_extra_desktops()

    def stop(self):
        for w in self.windows:
            try:
                w.destroy()
            except Exception:
                pass
        self.windows.clear()

class BITOS:
    """BITOS 06V6 — stable desktop shell and system services."""
    def __init__(self):
        self.version = "06V6"
        self.build = "BETA 29.12"
        self.current_user = "User"
        
        # Структура сборки: bitos/{ui,server,system}; учитываем регистр каталога.
        self.base_path = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        system_root = next((os.path.join(self.base_path, n) for n in ("system", "System")
                            if os.path.isdir(os.path.join(self.base_path, n))),
                           os.path.join(self.base_path, "system"))
        self.system_paths = {
            "root": system_root,
            "config": os.path.join(system_root, "Config"),
            "security": os.path.join(system_root, "Security"),
            "logs": os.path.join(system_root, "Logs"),
            "temp": os.path.join(system_root, "Temp"),
            "desktop_files": os.path.join(system_root, "DesktopFile"),
            "apps": os.path.join(system_root, "Apps"),
            "sounds": os.path.join(system_root, "Sounds"),
        }
        for p in self.system_paths.values():
            os.makedirs(p, exist_ok=True)
            
        home = os.path.expanduser("~")
        self.user_paths = {
            "home": home,
            "documents": os.path.join(home, "Documents"),
            "downloads": os.path.join(home, "Downloads"),
            "pictures": os.path.join(home, "Pictures"),
            "desktop": os.path.join(self.system_paths["desktop_files"], self.current_user)
        }
        self.documents_path = self.user_paths["documents"]
        self.downloads_path = self.user_paths["downloads"]
        self.pictures_path = self.user_paths["pictures"]
        self.secure_path = self.user_paths["documents"]
        
        self.ui_manager = UIManager(self)
        self.error_manager = init_error_manager(self)
        self.security = SecurityManager(self)
        # One server-side API for BIP packages; no UI API is loaded.
        self.api = BITOSAPI(self)
        self.input_blocker = InputBlocker()
        self.monitor_manager = MultiMonitorManager(self)
        self.sound_manager = SoundManager(self)
        self.sound_enabled = self.sound_manager.enabled
        self.task_manager = BackgroundTaskManager(self)
        self.ui_root = None
        self.desktop_instance = None
        self.dev_mode = False
        self.dev_password = "BIT642Os"

    def play_sound(self, name):
        """Play the corresponding bundled BITOS WAV sound asynchronously."""
        if not self.sound_enabled:
            return False
        return self.sound_manager.play(name)

    def toggle_sound(self):
        self.sound_enabled = self.sound_manager.toggle()
        return self.sound_enabled

    def run(self):
        from bitos.ui.windows import SplashScreen, LoginScreen
        
        # Дополнительный монитор создаётся после входа, когда доступно главное Tk-окно.
        # До этого момента отдельный Tk root создавать нельзя.
        
        # Короткая управляемая загрузка: не блокируем интерфейс длительными паузами.
        splash = SplashScreen(self)
        stages = [
            (15, "Загрузка ядра системы BITOS..."),
            (35, "Подготовка служб и файловой системы..."),
            (60, "Применение профиля производительности..."),
            (85, "Загрузка интерфейса..."),
            (100, "Система готова к входу.")
        ]
        delay = 0.12 if self.ui_manager.optimization_level <= 25 else 0.04
        for progress, caption in stages:
            splash.update_progress(progress, caption)
            try:
                splash.root.update_idletasks()
                splash.root.update()
            except Exception:
                break
            if delay:
                time.sleep(delay)
        splash.close()

        self.play_sound("startup")
        # Automatic self-tests are deliberately disabled on the two survival profiles.
        if self.ui_manager.automatic_checks_enabled:
            run_all_tests(self)
        
        self.input_blocker.start_blocking()
        login = LoginScreen(self.after_login, self)
        login.run()

    def after_login(self, username):
        from bitos.ui.windows import Desktop
        self.current_user = username
        self.user_paths["desktop"] = os.path.join(self.system_paths["desktop_files"], username)
        os.makedirs(self.user_paths["desktop"], exist_ok=True)
        
        self.security.log_access(username, "LOGIN", "SUCCESS")
        self.play_sound("logon")
        
        root = tk.Tk()
        self.ui_root = root
        desktop = Desktop(root, username, self)
        self.desktop_instance = desktop
        self.autosafe = AutoSafe(self, desktop)
        self.monitor_service = SystemMonitor(self)
        self.monitor_service.start()
        
        # Создаём окна дополнительных экранов после отображения главного окна.
        # Вызов до mainloop мог оставить Toplevel невидимым на некоторых системах.
        root.after(150, self.monitor_manager.show_all_desktops)
        
        def on_close():
            try:
                if hasattr(self, "autosafe"):
                    self.autosafe.stop(force_save=True)
            except Exception:
                pass
            self.input_blocker.stop_blocking()
            if hasattr(self, "monitor_service"):
                self.monitor_service.stop()
            self.monitor_manager.stop()
            self.task_manager.shutdown(wait=False)
            self.sound_manager.stop()
            try:
                self.api.close()
            except Exception:
                pass
            self.security.stop()
            try:
                self.error_manager.stop()
            except Exception:
                pass
            self.ui_root = None
            root.destroy()
            
        # A pending update is considered healthy after the desktop has remained
        # responsive for ten seconds; otherwise the launcher retries and rolls back.
        try:
            from bitos.server.updates import mark_boot_success
            root.after(10000, lambda: mark_boot_success(os.path.dirname(self.base_path)))
        except Exception:
            pass

        self._shutdown_callback = on_close
        root.protocol("WM_DELETE_WINDOW", on_close)
        root.mainloop()
        self._shutdown_callback = None