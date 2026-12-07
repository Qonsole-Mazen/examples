"""
Drive Sync - system tray app for Windows.

- First run: opens Settings to pick local folders and where each goes on Drive.
- Syncs several folder pairs (local -> Drive) in the background.
- Tray icon next to the clock: Start / Stop / Pause / Sync now / Report / Settings / Exit.
- Starts with Windows (can be turned off).
"""
import hashlib
import json
import logging
import logging.handlers
import os
import sys
import threading
import time
from pathlib import Path

import pystray
from PIL import Image, ImageDraw

from drive_sync import DriveSync, get_service, log

APP_NAME = "DriveSync"
APP_DIR = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
# User data (config, token, state, log) lives in %APPDATA%\DriveSync on Windows
DATA_DIR = Path(os.environ.get("APPDATA", APP_DIR)) / APP_NAME if os.name == "nt" else APP_DIR
DATA_DIR.mkdir(parents=True, exist_ok=True)
(DATA_DIR / "state").mkdir(exist_ok=True)
CONFIG_FILE = DATA_DIR / "config.json"
LOG_FILE = DATA_DIR / "drive_sync.log"
TOKEN_FILE = DATA_DIR / "token.json"
DEFAULT_CONFIG = {"pairs": [], "interval": 60, "delete": False, "autostart": True}


def credentials_file() -> Path:
    for p in (DATA_DIR / "credentials.json", APP_DIR / "credentials.json",
              Path(getattr(sys, "_MEIPASS", APP_DIR)) / "credentials.json"):
        if p.exists():
            return p
    return DATA_DIR / "credentials.json"


def drive_service():
    return get_service(credentials_file(), TOKEN_FILE)


# ---------------- config ----------------
def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
    # migrate the old single-folder config
    if cfg.get("local") and cfg.get("drive_folder") and not cfg["pairs"]:
        cfg["pairs"] = [{"local": cfg.pop("local"), "drive_id": cfg["drive_folder"],
                         "drive_name": cfg.pop("drive_folder")}]
    return cfg


def save_config(cfg: dict):
    CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def state_file(pair) -> Path:
    key = hashlib.sha1(f"{pair['local']}|{pair['drive_id']}".encode()).hexdigest()[:12]
    return DATA_DIR / "state" / f"{key}.json"


# ---------------- autostart (Windows registry) ----------------
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def autostart_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    pyw = Path(sys.executable).with_name("pythonw.exe")
    exe = pyw if pyw.exists() else Path(sys.executable)
    return f'"{exe}" "{Path(__file__).resolve()}"'


def set_autostart(enabled: bool):
    if os.name != "nt":
        return
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if enabled:
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, autostart_command())
        else:
            try:
                winreg.DeleteValue(k, APP_NAME)
            except FileNotFoundError:
                pass


def single_instance() -> bool:
    if os.name != "nt":
        return True
    import ctypes
    ctypes.windll.kernel32.CreateMutexW(None, False, "Global\\DriveSyncTrayMutex")
    return ctypes.windll.kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS


def open_settings(cfg, first_run=False) -> bool:
    from settings_ui import SettingsWindow
    if SettingsWindow(cfg, drive_service, first_run).open():
        save_config(cfg)
        set_autostart(cfg.get("autostart", True))
        return True
    return False


# ---------------- icons ----------------
COLORS = {"idle": (52, 168, 83), "syncing": (66, 133, 244),
          "paused": (251, 188, 5), "stopped": (128, 128, 128), "error": (234, 67, 53)}


def make_icon(state: str) -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((2, 2, 62, 62), fill=COLORS[state])
    if state == "paused":
        d.rectangle((22, 18, 28, 46), fill="white")
        d.rectangle((36, 18, 42, 46), fill="white")
    elif state == "stopped":
        d.rectangle((21, 21, 43, 43), fill="white")
    else:  # upload arrow
        d.polygon([(32, 12), (48, 32), (38, 32), (38, 50), (26, 50), (26, 32), (16, 32)],
                  fill="white")
    return img


# ---------------- app ----------------
class TrayApp:
    def __init__(self, cfg):
        self.cfg = cfg
        self.running = False
        self.pause_ev = threading.Event()   # set = paused
        self.stop_ev = threading.Event()    # set = stop requested
        self.wake_ev = threading.Event()    # set = sync now
        self.worker = None
        self.settings_open = threading.Lock()
        self.state = "stopped"
        self.pair_stats = {}                # pair index -> stats of the current pass
        self.totals = {"uploaded": 0, "updated": 0, "errors": 0}
        self.last_sync = "-"
        self.lock = threading.Lock()
        self.icon = pystray.Icon(APP_NAME, make_icon("stopped"), APP_NAME, self.build_menu())

    # ----- numbers -----
    def agg(self, key) -> int:
        return sum(s.get(key, 0) for s in self.pair_stats.values())

    def remaining(self) -> int:
        return max(self.agg("total") - self.agg("done"), 0)

    def status_line(self) -> str:
        labels = {"idle": "Up to date", "syncing": "Syncing", "paused": "Paused",
                  "stopped": "Stopped", "error": "Error"}
        txt = labels[self.state]
        if self.state in ("syncing", "paused") and self.agg("total"):
            txt += f" {self.agg('done')}/{self.agg('total')} (left {self.remaining()})"
        return txt

    def report(self) -> str:
        lines = [f"Status: {self.status_line()}"]
        for i, p in enumerate(self.cfg["pairs"]):
            s = self.pair_stats.get(i, {})
            left = max(s.get("total", 0) - s.get("done", 0), 0)
            name = Path(p["local"]).name or p["local"]
            lines.append(f"{name}: up {s.get('uploaded', 0)}, upd {s.get('updated', 0)}, "
                         f"left {left}, err {s.get('errors', 0)}")
        lines.append(f"Since start: up {self.totals['uploaded']}, "
                     f"upd {self.totals['updated']}, err {self.totals['errors']}")
        lines.append(f"Last sync: {self.last_sync}")
        return "\n".join(lines)

    def refresh(self):
        self.icon.icon = make_icon(self.state)
        self.icon.title = f"{APP_NAME} - {self.status_line()}"[:127]
        self.icon.update_menu()

    def set_state(self, st):
        self.state = st
        self.refresh()

    # ----- worker -----
    def wait_if_paused(self):
        while self.pause_ev.is_set() and not self.stop_ev.is_set():
            time.sleep(0.5)

    def one_pass(self, syncers):
        # 1) cheap scan of all folders first, so "left" covers everything
        self.pair_stats = {}
        scans = {}
        for i, s in syncers.items():
            pending, seen = s.scan()
            scans[i] = (pending, seen)
            self.pair_stats[i] = {"total": len(pending), "done": 0}
        if self.remaining():
            self.set_state("syncing")
        # 2) upload
        errors = 0
        for i, s in syncers.items():
            if self.stop_ev.is_set():
                break

            def progress(stats, i=i):
                self.pair_stats[i] = dict(stats)
                self.refresh()

            stats = s.run_once(progress, self.stop_ev.is_set, self.wait_if_paused, scans[i])
            for k in self.totals:
                self.totals[k] += stats.get(k, 0)
            errors += stats["errors"]
        self.last_sync = time.strftime("%Y-%m-%d %H:%M:%S")
        return errors

    def worker_loop(self):
        try:
            svc = drive_service()
            syncers = {}
            for i, p in enumerate(self.cfg["pairs"]):
                local = Path(p["local"])
                if not local.is_dir():
                    log.error("local folder not found: %s", local)
                    continue
                syncers[i] = DriveSync(svc, local.resolve(), p["drive_id"], state_file(p),
                                       self.cfg.get("delete", False))
        except Exception as e:
            log.exception("startup failed")
            self.running = False
            self.set_state("error")
            self.icon.notify(f"Could not start: {e}", APP_NAME)
            return

        while not self.stop_ev.is_set():
            if not self.pause_ev.is_set():
                try:
                    errors = self.one_pass(syncers)
                    if not self.stop_ev.is_set() and not self.pause_ev.is_set():
                        self.set_state("error" if errors else "idle")
                except Exception:
                    log.exception("sync failed")
                    self.set_state("error")
            self.wake_ev.wait(self.cfg.get("interval", 60))
            self.wake_ev.clear()
        self.running = False
        self.set_state("stopped")

    # ----- menu actions -----
    def start(self, *_):
        with self.lock:
            if self.running or not self.cfg["pairs"]:
                return
            self.stop_ev.clear()
            self.pause_ev.clear()
            self.wake_ev.clear()
            self.running = True
            self.set_state("syncing")
            self.worker = threading.Thread(target=self.worker_loop, daemon=True)
            self.worker.start()

    def stop(self, *_):
        self.stop_ev.set()
        self.pause_ev.clear()
        self.wake_ev.set()

    def toggle_pause(self, *_):
        if not self.running:
            return
        if self.pause_ev.is_set():
            self.pause_ev.clear()
            self.wake_ev.set()
            self.set_state("syncing")
        else:
            self.pause_ev.set()
            self.set_state("paused")

    def sync_now(self, *_):
        if self.running:
            self.pause_ev.clear()
            self.wake_ev.set()
        else:
            self.start()

    def show_report(self, *_):
        self.icon.notify(self.report()[:255], APP_NAME)

    def settings(self, *_):
        if not self.settings_open.acquire(blocking=False):
            return  # already open

        def run():
            try:
                if open_settings(self.cfg):
                    was_running = self.running
                    self.stop()
                    if self.worker:
                        self.worker.join()
                    self.pair_stats = {}
                    if was_running or self.cfg["pairs"]:
                        self.start()
                    self.refresh()
            finally:
                self.settings_open.release()
        threading.Thread(target=run, daemon=True).start()

    def toggle_autostart(self, *_):
        self.cfg["autostart"] = not self.cfg.get("autostart", True)
        save_config(self.cfg)
        set_autostart(self.cfg["autostart"])
        self.refresh()

    def open_folders(self, *_):
        if os.name == "nt":
            for p in self.cfg["pairs"]:
                if Path(p["local"]).is_dir():
                    os.startfile(p["local"])

    def open_log(self, *_):
        if os.name == "nt" and LOG_FILE.exists():
            os.startfile(str(LOG_FILE))

    def quit(self, *_):
        self.stop()
        self.icon.stop()

    def build_menu(self):
        I = pystray.MenuItem
        return pystray.Menu(
            I(lambda _: self.status_line(), None, enabled=False),
            I(lambda _: f"Uploaded {self.agg('uploaded')} | Updated {self.agg('updated')} | "
                        f"Left {self.remaining()}", None, enabled=False),
            I(lambda _: f"Folders: {len(self.cfg['pairs'])}", None, enabled=False),
            pystray.Menu.SEPARATOR,
            I("Start", self.start, enabled=lambda _: not self.running),
            I("Stop", self.stop, enabled=lambda _: self.running),
            I("Pause", self.toggle_pause, checked=lambda _: self.pause_ev.is_set(),
              enabled=lambda _: self.running),
            I("Sync now", self.sync_now),
            I("Report", self.show_report, default=True),  # also on double-click
            pystray.Menu.SEPARATOR,
            I("Open local folders", self.open_folders),
            I("Open log", self.open_log),
            I("Settings...", self.settings),
            I("Start with Windows", self.toggle_autostart,
              checked=lambda _: self.cfg.get("autostart", True)),
            pystray.Menu.SEPARATOR,
            I("Exit", self.quit),
        )

    def run(self):
        def setup(icon):
            icon.visible = True
            log.info("tray icon shown")
            try:
                icon.notify(f"Running - syncing {len(self.cfg['pairs'])} folder(s).\n"
                            "Icon is next to the clock (maybe under the ^ arrow).", APP_NAME)
            except Exception:
                pass
            self.start()
        self.icon.run(setup=setup)


def setup_logging():
    handler = logging.handlers.RotatingFileHandler(
        LOG_FILE, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[handler],
                        format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.ERROR)


def show_error(msg: str):
    """Message box that works even when there is no console (pythonw)."""
    try:
        import tkinter as tk
        from tkinter import messagebox
        r = tk.Tk(); r.withdraw(); r.attributes("-topmost", True)
        messagebox.showerror("Drive Sync", msg, parent=r)
        r.destroy()
    except Exception:
        if os.name == "nt":
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, msg, "Drive Sync", 0x10)


def main():
    setup_logging()
    log.info("starting (python %s, data dir %s)", sys.version.split()[0], DATA_DIR)
    threading.excepthook = lambda a: log.error(
        "thread crashed", exc_info=(a.exc_type, a.exc_value, a.exc_traceback))
    if not single_instance():
        show_error("Drive Sync is already running.\n"
                   "Look for its icon next to the clock (it may be under the ^ arrow).")
        sys.exit(0)
    cfg = load_config()
    if not credentials_file().exists():
        show_error(f"credentials.json not found.\nPut it next to this program or in:\n{DATA_DIR}")
        sys.exit(1)
    if not cfg["pairs"]:                    # first run -> setup window
        log.info("first run: opening settings")
        if not open_settings(cfg, first_run=True):
            log.info("settings cancelled")
            sys.exit(0)
    else:
        set_autostart(cfg.get("autostart", True))
    log.info("tray started with %d folder(s)", len(cfg["pairs"]))
    TrayApp(cfg).run()


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except BaseException as e:
        log.exception("fatal error")
        show_error(f"Drive Sync stopped because of an error:\n\n{type(e).__name__}: {e}"
                   f"\n\nDetails in:\n{LOG_FILE}")
        sys.exit(1)
