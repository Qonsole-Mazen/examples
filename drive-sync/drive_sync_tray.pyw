"""
Drive Sync - Windows tray app.

- First run: Settings window to add folders (local <-> Drive, upload-only or two-way).
- Runs in the background with an icon next to the clock; starts with Windows.
- Dashboard window: live progress, speed, per-folder status, recent activity.
- Instant sync (watches folders), speed limits, exclusions, sync schedule.
- Running it again while it runs opens the dashboard.
"""
import collections
import hashlib
import json
import logging
import logging.handlers
import os
import socket
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pystray
from PIL import Image, ImageDraw

from drive_sync import (DEFAULT_EXCLUDES, Cancelled, DriveSync, Hooks, SyncOptions,
                        Throttle, get_service, log)

APP_NAME = "DriveSync"
APP_DIR = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
# User data (config, token, state, log) lives in %APPDATA%\DriveSync on Windows
DATA_DIR = Path(os.environ.get("APPDATA", APP_DIR)) / APP_NAME if os.name == "nt" else APP_DIR / ".data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
(DATA_DIR / "state").mkdir(exist_ok=True)
CONFIG_FILE = DATA_DIR / "config.json"
LOG_FILE = DATA_DIR / "drive_sync.log"
TOKEN_FILE = DATA_DIR / "token.json"
PORT_FILE = DATA_DIR / "ipc_port"
DEFAULT_CONFIG = {"pairs": [], "interval": 60, "realtime": True, "delete": False,
                  "autostart": True, "upload_kbps": 0, "download_kbps": 0, "max_size_mb": 0,
                  "excludes": list(DEFAULT_EXCLUDES),
                  "schedule": {"enabled": False, "start": "00:00", "end": "08:00"}}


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
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy
    if CONFIG_FILE.exists():
        cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
    # migrate the old single-folder config
    if cfg.get("local") and cfg.get("drive_folder") and not cfg["pairs"]:
        cfg["pairs"] = [{"local": cfg.pop("local"), "drive_id": cfg["drive_folder"],
                         "drive_name": cfg.pop("drive_folder")}]
    for p in cfg["pairs"]:
        p.setdefault("mode", "upload")
    return cfg


def save_config(cfg: dict):
    CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def state_file(pair) -> Path:
    key = hashlib.sha1(f"{pair['local']}|{pair['drive_id']}".encode()).hexdigest()[:12]
    return DATA_DIR / "state" / f"{key}.json"


def in_schedule(cfg, now=None) -> bool:
    sc = cfg.get("schedule") or {}
    if not sc.get("enabled"):
        return True
    t = (now or datetime.now()).strftime("%H:%M")
    a, b = sc.get("start", "00:00"), sc.get("end", "23:59")
    return a <= t < b if a <= b else (t >= a or t < b)  # window may cross midnight


# ---------------- Windows integration ----------------
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def autostart_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --background'
    pyw = Path(sys.executable).with_name("pythonw.exe")
    exe = pyw if pyw.exists() else Path(sys.executable)
    return f'"{exe}" "{Path(__file__).resolve()}" --background'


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


def ask_running_instance_to_show() -> bool:
    try:
        port = int(PORT_FILE.read_text())
        with socket.create_connection(("127.0.0.1", port), timeout=2) as c:
            c.sendall(b"show")
        return True
    except (OSError, ValueError):
        return False


def show_error(msg: str):
    """Message box that works even without a console (pythonw)."""
    if os.name == "nt":
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, msg, "Drive Sync", 0x10)
        return
    try:
        import tkinter as tk
        from tkinter import messagebox
        r = tk.Tk()
        r.withdraw()
        messagebox.showerror("Drive Sync", msg, parent=r)
        r.destroy()
    except Exception:
        print(msg, file=sys.stderr)


# ---------------- icons ----------------
COLORS = {"idle": (52, 168, 83), "syncing": (66, 133, 244), "checking": (66, 133, 244),
          "paused": (251, 188, 5), "scheduled": (156, 39, 176), "stopped": (128, 128, 128),
          "error": (234, 67, 53)}


def make_icon(state: str) -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((2, 2, 62, 62), fill=COLORS[state])
    if state == "paused":
        d.rectangle((22, 18, 28, 46), fill="white")
        d.rectangle((36, 18, 42, 46), fill="white")
    elif state == "stopped":
        d.rectangle((21, 21, 43, 43), fill="white")
    elif state == "scheduled":  # clock
        d.ellipse((14, 14, 50, 50), outline="white", width=4)
        d.line((32, 32, 32, 20), fill="white", width=4)
        d.line((32, 32, 41, 36), fill="white", width=4)
    else:  # up/down arrows
        d.polygon([(24, 10), (36, 24), (28, 24), (28, 40), (20, 40), (20, 24), (12, 24)], fill="white")
        d.polygon([(40, 54), (52, 40), (44, 40), (44, 24), (36, 24), (36, 40), (28, 40)], fill="white")
    return img


# ---------------- folder watching ----------------
class Watcher:
    """Wakes the sync loop when files change (watchdog)."""

    def __init__(self, on_change):
        self.on_change = on_change
        self.observer = None

    def start(self, syncers):
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer
        on_change = self.on_change

        class Handler(FileSystemEventHandler):
            def __init__(self, syncer):
                self.s = syncer
                self.root = str(syncer.local_root)

            def on_any_event(self, ev):
                if ev.event_type in ("opened", "closed_no_write"):
                    return
                if ev.is_directory and ev.event_type == "modified":
                    return
                for p in (ev.src_path, getattr(ev, "dest_path", "")):
                    if not p:
                        continue
                    rel = os.path.relpath(p, self.root).replace("\\", "/")
                    if rel != "." and not rel.startswith("..") and not self.s.excluded(rel):
                        on_change()
                        return

        self.observer = Observer()
        for s in syncers.values():
            self.observer.schedule(Handler(s), str(s.local_root), recursive=True)
        self.observer.start()

    def stop(self):
        if self.observer:
            self.observer.stop()
            self.observer.join(5)
            self.observer = None


class PairHooks(Hooks):
    def __init__(self, app, i, name):
        self.app, self.i, self.name = app, i, name

    def progress(self, stats):
        self.app.pair_stats[self.i] = stats
        self.app.refresh_soon()

    def transferred(self, n):
        self.app.add_bytes(n)

    def event(self, kind, text):
        self.app.add_event(kind, text, self.name)

    def check(self):
        self.app.gate()


# ---------------- app ----------------
class TrayApp:
    def __init__(self, cfg, ui):
        self.cfg = cfg
        self.ui = ui
        self.active_pairs = list(cfg["pairs"])
        self.running = False
        self.pause_ev = threading.Event()   # set = paused
        self.stop_ev = threading.Event()    # set = stop requested
        self.wake_ev = threading.Event()    # set = run a pass now
        self.force_once = False             # "Sync now" ignores the schedule once
        self.fs_dirty = False
        self.last_fs = 0.0
        self.worker = None
        self.lock = threading.Lock()
        self.state = "stopped"
        self.pair_stats, self.pair_status, self.pair_last, self.warned = {}, {}, {}, {}
        self.totals = {k: 0 for k in ("uploaded", "updated", "downloaded", "deleted",
                                      "conflicts", "errors")}
        self.events = collections.deque(maxlen=300)
        self.samples = collections.deque(maxlen=60)  # (time, bytes) for speed
        self.bytes_session = 0
        self.last_sync = "-"
        self.last_refresh = 0.0
        self.dashboard = None
        self.settings_win = None
        self.watcher = Watcher(self.on_fs_change)
        self.icon = pystray.Icon(APP_NAME, make_icon("stopped"), APP_NAME, self.build_menu())

    # ----- numbers -----
    def agg(self, key) -> int:
        return sum(s.get(key, 0) for s in list(self.pair_stats.values()))

    def remaining(self) -> int:
        return max(self.agg("total") - self.agg("done"), 0)

    def speed(self) -> float:
        now = time.monotonic()
        recent = [(t, b) for t, b in list(self.samples) if now - t <= 5]
        if len(recent) < 2:
            return 0.0
        (t0, b0), (t1, b1) = recent[0], recent[-1]
        return (b1 - b0) / max(t1 - t0, 0.5) if now - t1 < 2 else 0.0

    def add_bytes(self, n):
        self.bytes_session += n
        now = time.monotonic()
        if not self.samples or now - self.samples[-1][0] >= 0.3:
            self.samples.append((now, self.bytes_session))

    def add_event(self, kind, text, folder):
        self.events.appendleft((time.strftime("%H:%M:%S"), kind, text, folder))
        if kind in self.totals:  # live "since start" counters
            self.totals[kind] += 1

    def status_line(self) -> str:
        labels = {"idle": "Up to date", "syncing": "Syncing", "checking": "Checking for changes",
                  "paused": "Paused", "scheduled": "Waiting for sync hours",
                  "stopped": "Stopped", "error": "Up to date, with errors"}
        txt = labels[self.state]
        if self.state in ("syncing", "paused", "scheduled") and self.agg("total"):
            txt += f" - {self.agg('done')}/{self.agg('total')} ({self.remaining()} left)"
        return txt

    def snapshot(self) -> dict:
        cur = None
        for s in list(self.pair_stats.values()):
            if s.get("current"):
                cur = (s["current"], s.get("current_size", 0), s.get("current_done", 0))
        pairs = []
        for i, p in enumerate(self.active_pairs):
            s = self.pair_stats.get(i, {})
            pairs.append({"local": p["local"], "drive": p["drive_name"],
                          "mode": "Two-way" if p.get("mode") == "two_way" else "Upload",
                          "status": self.pair_status.get(i, "-"), "done": s.get("done", 0),
                          "total": s.get("total", 0), "last": self.pair_last.get(i, "-")})
        return {"state": self.state, "status": self.status_line(), "running": self.running,
                "paused": self.pause_ev.is_set(), "totals": dict(self.totals), "pairs": pairs,
                "current": cur, "bytes_total": self.agg("bytes_total"),
                "bytes_done": self.agg("bytes_done"), "total": self.agg("total"),
                "done": self.agg("done"), "left": self.remaining(), "speed": self.speed(),
                "events": list(self.events)[:200]}

    def report(self) -> str:
        t = self.totals
        return (f"{self.status_line()}\n"
                f"Uploaded {t['uploaded']}, updated {t['updated']}, downloaded {t['downloaded']}, "
                f"deleted {t['deleted']}, errors {t['errors']}\n"
                f"Last sync: {self.last_sync}")

    def refresh(self):
        self.last_refresh = time.monotonic()
        self.icon.icon = make_icon(self.state)
        self.icon.title = f"{APP_NAME} - {self.status_line()}"[:127]
        self.icon.update_menu()

    def refresh_soon(self):
        if time.monotonic() - self.last_refresh > 1:
            self.refresh()

    def set_state(self, st):
        if self.state != st:
            self.state = st
            self.refresh()

    # ----- worker -----
    def on_fs_change(self):
        self.last_fs = time.monotonic()
        self.fs_dirty = True
        self.wake_ev.set()

    def gate(self):
        """Called before each file and chunk: blocks while paused / outside sync hours."""
        blocked = False
        while True:
            if self.stop_ev.is_set():
                raise Cancelled
            if self.pause_ev.is_set():
                self.set_state("paused")
            elif not self.force_once and not in_schedule(self.cfg):
                self.set_state("scheduled")
            else:
                if blocked:
                    self.set_state("syncing")
                return
            blocked = True
            time.sleep(0.5)

    def build_syncers(self, svc):
        c = self.cfg
        up, down = Throttle(c.get("upload_kbps", 0)), Throttle(c.get("download_kbps", 0))
        syncers = {}
        for i, p in enumerate(self.active_pairs):
            opts = SyncOptions(mode=p.get("mode", "upload"), delete=c.get("delete", False),
                               excludes=c.get("excludes", DEFAULT_EXCLUDES),
                               max_size_mb=c.get("max_size_mb", 0), up=up, down=down)
            syncers[i] = DriveSync(svc, Path(p["local"]).resolve(), p["drive_id"],
                                   state_file(p), opts)
        return syncers

    def one_pass(self, syncers) -> bool:
        """Plan every folder first (so 'left' covers everything), then transfer.
        Returns True if another pass should follow soon."""
        self.pass_errors = 0
        self.set_state("checking")
        plans = {}
        for i, s in syncers.items():
            if self.stop_ev.is_set():
                return False
            if not s.local_root.is_dir():
                self.pair_status[i] = "Folder not found"
                self.pair_stats.pop(i, None)
                continue
            try:
                plans[i] = s.plan()
            except Exception as e:
                log.exception("planning failed for %s", s.local_root)
                self.pair_status[i] = "Error (see log)"
                self.add_event("errors", f"Could not check folder: {e}", s.local_root.name)
                self.pass_errors += 1
                continue
            self.pair_stats[i] = s.new_stats(plans[i])
            w = plans[i].warning
            if w and self.warned.get(i) != w:
                self.add_event("warning", w, s.local_root.name)
                self.icon.notify(w[:250], APP_NAME)
            self.warned[i] = w

        again = False
        for i, plan in plans.items():
            if self.stop_ev.is_set():
                break
            s = syncers[i]
            if plan.actions:
                self.set_state("syncing")
                self.pair_status[i] = "Syncing"
            stats = s.execute(plan, PairHooks(self, i, s.local_root.name), self.pair_stats[i])
            self.pass_errors += stats["errors"]
            again |= bool(plan.deferred or stats.get("again"))
            if not self.stop_ev.is_set():
                self.pair_status[i] = f"{stats['errors']} error(s)" if stats["errors"] else "Up to date"
                self.pair_last[i] = time.strftime("%Y-%m-%d %H:%M")
        self.last_sync = time.strftime("%Y-%m-%d %H:%M:%S")
        return again

    def worker_loop(self):
        try:
            self.set_state("checking")
            syncers = self.build_syncers(drive_service())
        except Exception as e:
            log.exception("startup failed")
            self.running = False
            self.set_state("error")
            self.add_event("errors", f"Could not start: {e}", "-")
            self.icon.notify(f"Could not start: {e}"[:250], APP_NAME)
            return
        if self.cfg.get("realtime", True):
            try:
                self.watcher.start(syncers)
            except Exception:
                log.exception("could not watch folders; using the interval only")
        try:
            while not self.stop_ev.is_set():
                if self.pause_ev.is_set():
                    self.set_state("paused")
                    self.wake_ev.wait(1)
                    self.wake_ev.clear()
                    continue
                if not self.force_once and not in_schedule(self.cfg):
                    self.set_state("scheduled")
                    self.wake_ev.wait(30)
                    self.wake_ev.clear()
                    continue
                self.fs_dirty = False
                again = False
                try:
                    again = self.one_pass(syncers)
                    if not self.stop_ev.is_set() and not self.pause_ev.is_set():
                        self.set_state("error" if self.pass_errors else "idle")
                except Cancelled:
                    pass
                except Exception:
                    log.exception("sync failed")
                    self.set_state("error")
                self.force_once = False
                timeout = 0.1 if self.fs_dirty else 3 if again else self.cfg.get("interval", 60)
                self.wake_ev.wait(timeout)
                self.wake_ev.clear()
                t0 = time.monotonic()  # let bursts of file changes settle (max 30 s)
                while (self.fs_dirty and time.monotonic() - self.last_fs < 2
                       and time.monotonic() - t0 < 30 and not self.stop_ev.is_set()):
                    time.sleep(0.3)
        finally:
            self.watcher.stop()
            self.running = False
            self.set_state("stopped")

    # ----- controls -----
    def start(self, *_):
        with self.lock:
            if self.running or not self.cfg["pairs"]:
                return
            self.active_pairs = list(self.cfg["pairs"])
            self.stop_ev.clear()
            self.pause_ev.clear()
            self.wake_ev.clear()
            self.running = True
            self.worker = threading.Thread(target=self.worker_loop, name="sync", daemon=True)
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
        else:
            self.pause_ev.set()
            self.set_state("paused")

    def sync_now(self, *_):
        self.force_once = True
        if self.running:
            self.pause_ev.clear()
            self.wake_ev.set()
        else:
            self.start()

    def show_report(self, *_):
        self.icon.notify(self.report()[:255], APP_NAME)

    def show_dashboard(self, *_):
        def run():
            if self.dashboard is None or not self.dashboard.winfo_exists():
                from dashboard_ui import Dashboard
                self.dashboard = Dashboard(self.ui.root, self)
            self.dashboard.show()
        self.ui.call(run)

    def settings(self, *_):
        def run():
            if self.settings_win is not None and self.settings_win.winfo_exists():
                self.settings_win.lift()
                return
            from settings_ui import SettingsWindow
            self.settings_win = SettingsWindow(self.ui.root, self.cfg, drive_service,
                                               on_done=self.after_settings)
        self.ui.call(run)

    def after_settings(self, saved):
        self.settings_win = None
        if not saved:
            return
        save_config(self.cfg)
        set_autostart(self.cfg.get("autostart", True))

        def restart():
            self.stop()
            if self.worker:
                self.worker.join()
            self.pair_stats, self.pair_status, self.pair_last = {}, {}, {}
            self.active_pairs = list(self.cfg["pairs"])
            self.start()
            self.refresh()
        threading.Thread(target=restart, daemon=True).start()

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
        self.ui.quit()

    def build_menu(self):
        I = pystray.MenuItem
        return pystray.Menu(
            I("Open Drive Sync", self.show_dashboard, default=True),  # also on double-click
            I(lambda _: self.status_line(), None, enabled=False),
            pystray.Menu.SEPARATOR,
            I("Start", self.start, enabled=lambda _: not self.running),
            I("Stop", self.stop, enabled=lambda _: self.running),
            I("Pause", self.toggle_pause, checked=lambda _: self.pause_ev.is_set(),
              enabled=lambda _: self.running),
            I("Sync now", self.sync_now),
            I("Report", self.show_report),
            pystray.Menu.SEPARATOR,
            I("Settings...", self.settings),
            I("Start with Windows", self.toggle_autostart,
              checked=lambda _: self.cfg.get("autostart", True)),
            pystray.Menu.SEPARATOR,
            I("Exit", self.quit),
        )

    def serve_show_requests(self):
        """Another launch of the app asks this one to open the dashboard."""
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        PORT_FILE.write_text(str(srv.getsockname()[1]))

        def loop():
            while True:
                try:
                    conn, _ = srv.accept()
                    with conn:
                        if conn.recv(16) == b"show":
                            self.show_dashboard()
                except OSError:
                    time.sleep(1)
        threading.Thread(target=loop, name="ipc", daemon=True).start()

    def run(self, show_dashboard=False):
        def setup(icon):
            icon.visible = True
            log.info("tray icon shown")
            self.serve_show_requests()
            self.start()
            if show_dashboard:
                self.show_dashboard()
            else:
                try:
                    icon.notify(f"Running - syncing {len(self.cfg['pairs'])} folder(s).", APP_NAME)
                except Exception:
                    pass
        self.icon.run(setup=setup)


def setup_logging():
    handler = logging.handlers.RotatingFileHandler(
        LOG_FILE, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[handler],
                        format="%(asctime)s %(levelname)s %(threadName)s %(message)s")
    logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.ERROR)
    logging.getLogger("watchdog").setLevel(logging.WARNING)


def main():
    setup_logging()
    background = "--background" in sys.argv  # set when started with Windows
    log.info("starting (python %s, data dir %s)", sys.version.split()[0], DATA_DIR)
    threading.excepthook = lambda a: log.error(
        "thread crashed", exc_info=(a.exc_type, a.exc_value, a.exc_traceback))
    if not single_instance():
        if not background and not ask_running_instance_to_show():
            show_error("Drive Sync is already running.\n"
                       "Look for its icon next to the clock (it may be under the ^ arrow).")
        sys.exit(0)
    if not credentials_file().exists():
        show_error(f"credentials.json not found.\nPut it next to this program or in:\n{DATA_DIR}")
        sys.exit(1)

    from dashboard_ui import UIHost
    ui = UIHost()
    cfg = load_config()
    first_run = not cfg["pairs"]
    if first_run:
        log.info("first run: opening settings")
        done, result = threading.Event(), {}

        def open_first():
            from settings_ui import SettingsWindow
            SettingsWindow(ui.root, cfg, drive_service, first_run=True,
                           on_done=lambda saved: (result.update(saved=saved), done.set()))
        ui.call(open_first)
        done.wait()
        if not result.get("saved"):
            log.info("settings cancelled")
            ui.quit()
            sys.exit(0)
        save_config(cfg)
    set_autostart(cfg.get("autostart", True))
    log.info("tray started with %d folder(s)", len(cfg["pairs"]))
    TrayApp(cfg, ui).run(show_dashboard=first_run or not background)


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
