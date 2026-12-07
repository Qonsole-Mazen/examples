"""
Drive Sync - system tray app for Windows.

- Runs in the background (no console window) with an icon next to the clock.
- Menu: Start / Stop / Pause-Resume / Sync now / Report / Settings / Start with Windows / Exit.
- Shows how many files were uploaded and how many are left.
- Settings saved in config.json next to this file.
"""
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
CONFIG_FILE = APP_DIR / "config.json"
LOG_FILE = APP_DIR / "drive_sync.log"
DEFAULT_CONFIG = {"local": "", "drive_folder": "", "interval": 60,
                  "delete": False, "autostart": True}


# ---------------- config ----------------
def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
    return cfg


def save_config(cfg: dict):
    CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def ask_settings(cfg: dict) -> bool:
    """Small Tk dialogs to choose the local folder and Drive folder ID."""
    import tkinter as tk
    from tkinter import filedialog, simpledialog, messagebox
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    local = filedialog.askdirectory(parent=root, title="Choose the local folder to sync",
                                    initialdir=cfg.get("local") or str(Path.home()))
    if not local:
        root.destroy()
        return False
    drive = simpledialog.askstring(
        "Drive folder", "Google Drive folder ID or link:",
        initialvalue=cfg.get("drive_folder", ""), parent=root)
    if not drive:
        root.destroy()
        return False
    drive = drive.strip().rstrip("/").split("/")[-1].split("?")[0]
    interval = simpledialog.askinteger(
        "Interval", "Check for changes every N seconds:",
        initialvalue=cfg.get("interval", 60), minvalue=10, parent=root)
    delete = messagebox.askyesno(
        "Deleted files", "Delete files from Drive (to Trash) when you delete them locally?",
        parent=root)
    root.destroy()
    cfg.update(local=local, drive_folder=drive, interval=interval or 60, delete=delete)
    save_config(cfg)
    return True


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
    def __init__(self):
        self.cfg = load_config()
        self.running = False
        self.pause_ev = threading.Event()   # set = paused
        self.stop_ev = threading.Event()    # set = stop requested
        self.wake_ev = threading.Event()    # set = sync now
        self.worker = None
        self.state = "stopped"
        self.stats = {}
        self.totals = {"uploaded": 0, "updated": 0, "errors": 0}
        self.last_sync = "—"
        self.lock = threading.Lock()
        self.icon = pystray.Icon(APP_NAME, make_icon("stopped"), APP_NAME, self.build_menu())

    # ----- status text -----
    def remaining(self) -> int:
        s = self.stats
        return max(s.get("total", 0) - s.get("done", 0), 0)

    def status_line(self) -> str:
        labels = {"idle": "Up to date", "syncing": "Syncing", "paused": "Paused",
                  "stopped": "Stopped", "error": "Error"}
        txt = labels[self.state]
        if self.state in ("syncing", "paused") and self.stats.get("total"):
            txt += f" {self.stats['done']}/{self.stats['total']} (left {self.remaining()})"
        return txt

    def report(self) -> str:
        s = self.stats
        return (f"Status: {self.status_line()}\n"
                f"This pass: uploaded {s.get('uploaded', 0)}, updated {s.get('updated', 0)}, "
                f"left {self.remaining()}, errors {s.get('errors', 0)}\n"
                f"Since start: uploaded {self.totals['uploaded']}, "
                f"updated {self.totals['updated']}, errors {self.totals['errors']}\n"
                f"Last sync: {self.last_sync}")

    def refresh(self):
        self.icon.icon = make_icon(self.state)
        self.icon.title = f"{APP_NAME} - {self.status_line()}"[:127]
        self.icon.update_menu()

    def set_state(self, st):
        self.state = st
        self.refresh()

    # ----- worker -----
    def on_progress(self, stats):
        self.stats = dict(stats)
        if not self.pause_ev.is_set():
            self.state = "syncing" if self.remaining() else self.state
        self.refresh()

    def wait_if_paused(self):
        while self.pause_ev.is_set() and not self.stop_ev.is_set():
            time.sleep(0.5)

    def worker_loop(self):
        try:
            svc = get_service(APP_DIR / "credentials.json", APP_DIR / "token.json")
            syncer = DriveSync(svc, Path(self.cfg["local"]).resolve(), self.cfg["drive_folder"],
                               APP_DIR / f".sync_state_{self.cfg['drive_folder']}.json",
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
                    stats = syncer.run_once(self.on_progress, self.stop_ev.is_set,
                                            self.wait_if_paused)
                    for k in self.totals:
                        self.totals[k] += stats.get(k, 0)
                    self.last_sync = time.strftime("%Y-%m-%d %H:%M:%S")
                    if stats["uploaded"] or stats["updated"]:
                        log.info("pass done: %s", stats)
                    if not self.stop_ev.is_set():
                        self.set_state("error" if stats["errors"] else "idle")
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
            if self.running:
                return
            if not self.cfg.get("local") or not self.cfg.get("drive_folder"):
                if not ask_settings(self.cfg):
                    return
            self.stop_ev.clear()
            self.pause_ev.clear()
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
        self.icon.notify(self.report(), APP_NAME)

    def settings(self, *_):
        def run():
            if ask_settings(self.cfg):
                was_running = self.running
                self.stop()
                if self.worker:
                    self.worker.join()
                if was_running:
                    self.start()
        threading.Thread(target=run, daemon=True).start()

    def toggle_autostart(self, *_):
        self.cfg["autostart"] = not self.cfg.get("autostart", True)
        save_config(self.cfg)
        set_autostart(self.cfg["autostart"])
        self.refresh()

    def open_folder(self, *_):
        if self.cfg.get("local") and os.name == "nt":
            os.startfile(self.cfg["local"])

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
            I(lambda _: f"Uploaded {self.stats.get('uploaded', 0)} | "
                        f"Updated {self.stats.get('updated', 0)} | Left {self.remaining()}",
              None, enabled=False),
            pystray.Menu.SEPARATOR,
            I("Start", self.start, enabled=lambda _: not self.running),
            I("Stop", self.stop, enabled=lambda _: self.running),
            I("Pause", self.toggle_pause, checked=lambda _: self.pause_ev.is_set(),
              enabled=lambda _: self.running),
            I("Sync now", self.sync_now),
            I("Report", self.show_report, default=True),  # also on double-click
            pystray.Menu.SEPARATOR,
            I("Open local folder", self.open_folder),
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
            set_autostart(self.cfg.get("autostart", True))
            self.start()
        self.icon.run(setup=setup)


def setup_logging():
    handler = logging.handlers.RotatingFileHandler(
        LOG_FILE, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[handler],
                        format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.ERROR)


if __name__ == "__main__":
    setup_logging()
    if not single_instance():
        sys.exit(0)
    TrayApp().run()
