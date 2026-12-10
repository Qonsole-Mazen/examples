"""
UI thread + dashboard window for Drive Sync.

UIHost runs one hidden Tk root in its own thread; every window (dashboard,
settings) is a Toplevel created through UIHost.call(), so Tk is only ever
touched from that thread while the tray icon owns the main thread.
"""
import logging
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk

log = logging.getLogger("drive_sync")

STATE_COLORS = {"idle": "#34a853", "syncing": "#4285f4", "checking": "#4285f4",
                "paused": "#fbbc05", "scheduled": "#9c27b0", "stopped": "#808080",
                "error": "#ea4335"}
EVENT_LABELS = {"uploaded": "Uploaded", "updated": "Updated", "downloaded": "Downloaded",
                "deleted": "Deleted", "conflicts": "Conflict", "errors": "Error",
                "warning": "Warning"}
TOTALS = [("uploaded", "Uploaded"), ("updated", "Updated"), ("downloaded", "Downloaded"),
          ("deleted", "Deleted"), ("conflicts", "Conflicts"), ("errors", "Errors")]


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def human_time(sec: float) -> str:
    sec = int(sec)
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


class UIHost:
    def __init__(self):
        self.q = queue.Queue()
        self.ready = threading.Event()
        self.root = None
        threading.Thread(target=self._run, name="ui", daemon=True).start()
        self.ready.wait()

    def _run(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.ready.set()
        self._poll()
        self.root.mainloop()

    def _poll(self):
        while True:
            try:
                fn = self.q.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception:
                log.exception("UI action failed")
        self.root.after(100, self._poll)

    def call(self, fn):
        """Run fn() on the UI thread."""
        self.q.put(fn)

    def quit(self):
        self.call(self.root.quit)


class Dashboard(tk.Toplevel):
    """Live status window. `app` must provide snapshot() and the control methods."""

    def __init__(self, master, app):
        super().__init__(master)
        self.app = app
        self.title("Drive Sync")
        self.geometry("940x640")
        self.minsize(760, 520)
        self.protocol("WM_DELETE_WINDOW", self.withdraw)  # closing only hides it
        self.last_events = None

        # header: status + controls
        top = ttk.Frame(self, padding=(12, 10))
        top.pack(fill="x")
        self.dot = tk.Canvas(top, width=18, height=18, highlightthickness=0)
        self.dot.pack(side="left")
        self.dot_item = self.dot.create_oval(2, 2, 16, 16, fill="gray", outline="")
        self.status = ttk.Label(top, text="", font=("Segoe UI", 12, "bold"))
        self.status.pack(side="left", padx=8)
        self.btn = {}
        for key, text, cmd in (("settings", "Settings...", app.settings),
                               ("sync", "Sync now", app.sync_now),
                               ("pause", "Pause", app.toggle_pause),
                               ("stop", "Stop", app.stop),
                               ("start", "Start", app.start)):
            b = ttk.Button(top, text=text, command=cmd)
            b.pack(side="right", padx=2)
            self.btn[key] = b

        # totals since start
        tot = ttk.Frame(self, padding=(12, 0))
        tot.pack(fill="x")
        ttk.Label(tot, text="Since start:", foreground="#666").pack(side="left", padx=(0, 10))
        self.tot = {}
        for key, label in TOTALS:
            f = ttk.Frame(tot, padding=(0, 4, 22, 4))
            f.pack(side="left")
            ttk.Label(f, text=label, foreground="#666").pack(anchor="w")
            v = ttk.Label(f, text="0", font=("Segoe UI", 14, "bold"))
            v.pack(anchor="w")
            self.tot[key] = v

        # progress
        pf = ttk.LabelFrame(self, text="Progress", padding=10)
        pf.pack(fill="x", padx=12, pady=6)
        pf.columnconfigure(1, weight=1)
        ttk.Label(pf, text="Current file:").grid(row=0, column=0, sticky="w")
        self.cur_lbl = ttk.Label(pf, text="-")
        self.cur_lbl.grid(row=0, column=1, sticky="w", padx=6)
        self.cur_bar = ttk.Progressbar(pf, maximum=1000)
        self.cur_bar.grid(row=1, column=0, columnspan=3, sticky="we", pady=(2, 8))
        ttk.Label(pf, text="This round:").grid(row=2, column=0, sticky="w")
        self.all_lbl = ttk.Label(pf, text="-")
        self.all_lbl.grid(row=2, column=1, sticky="w", padx=6)
        self.speed_lbl = ttk.Label(pf, text="", font=("Segoe UI", 10, "bold"))
        self.speed_lbl.grid(row=2, column=2, sticky="e")
        self.all_bar = ttk.Progressbar(pf, maximum=1000)
        self.all_bar.grid(row=3, column=0, columnspan=3, sticky="we", pady=(2, 0))

        # folders
        ff = ttk.LabelFrame(self, text="Folders", padding=6)
        ff.pack(fill="x", padx=12, pady=6)
        cols = (("local", "On this computer", 230), ("drive", "On Google Drive", 200),
                ("mode", "Mode", 80), ("status", "Status", 120), ("prog", "Progress", 90),
                ("last", "Last sync", 130))
        self.ftree = ttk.Treeview(ff, columns=[c[0] for c in cols], show="headings", height=4)
        for c, text, w in cols:
            self.ftree.heading(c, text=text)
            self.ftree.column(c, width=w, stretch=c in ("local", "drive"))
        self.ftree.pack(fill="x")

        # activity
        af = ttk.LabelFrame(self, text="Recent activity", padding=6)
        af.pack(fill="both", expand=True, padx=12, pady=(6, 6))
        cols = (("time", "Time", 70), ("what", "What", 90), ("file", "File", 520),
                ("folder", "Folder", 140))
        self.atree = ttk.Treeview(af, columns=[c[0] for c in cols], show="headings")
        for c, text, w in cols:
            self.atree.heading(c, text=text)
            self.atree.column(c, width=w, stretch=c == "file")
        sb = ttk.Scrollbar(af, orient="vertical", command=self.atree.yview)
        self.atree.configure(yscrollcommand=sb.set)
        self.atree.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        self.atree.tag_configure("errors", foreground="#c62828")
        self.atree.tag_configure("conflicts", foreground="#e65100")
        self.atree.tag_configure("warning", foreground="#e65100")

        bottom = ttk.Frame(self, padding=(12, 0, 12, 10))
        bottom.pack(fill="x")
        ttk.Button(bottom, text="Open log", command=app.open_log).pack(side="left")
        ttk.Button(bottom, text="Open local folders", command=app.open_folders).pack(side="left", padx=6)
        self.tick()

    def show(self):
        self.deiconify()
        self.lift()
        self.attributes("-topmost", True)
        self.after(500, lambda: self.attributes("-topmost", False))
        self.focus_force()
        self.update_view()

    def tick(self):
        if self.state() != "withdrawn":
            try:
                self.update_view()
            except Exception:
                log.exception("dashboard refresh failed")
        self.after(700, self.tick)

    def update_view(self):
        s = self.app.snapshot()
        self.dot.itemconfigure(self.dot_item, fill=STATE_COLORS.get(s["state"], "gray"))
        self.status.configure(text=s["status"])
        self.btn["start"].state(["disabled"] if s["running"] else ["!disabled"])
        self.btn["stop"].state(["!disabled"] if s["running"] else ["disabled"])
        self.btn["pause"].state(["!disabled"] if s["running"] else ["disabled"])
        self.btn["pause"].configure(text="Resume" if s["paused"] else "Pause")
        for key, _ in TOTALS:
            self.tot[key].configure(text=str(s["totals"].get(key, 0)))

        cur = s["current"]
        if cur:
            rel, size, done = cur
            self.cur_lbl.configure(text=f"{rel}  ({human_bytes(done)} / {human_bytes(size)})")
            self.cur_bar["value"] = 1000 * done / size if size else 0
        else:
            self.cur_lbl.configure(text="-")
            self.cur_bar["value"] = 0
        bt, bd = s["bytes_total"], s["bytes_done"]
        self.all_lbl.configure(text=(f"{s['done']} of {s['total']} files, {s['left']} left  "
                                     f"({human_bytes(bd)} / {human_bytes(bt)})") if s["total"] else "Nothing to do")
        self.all_bar["value"] = 1000 * bd / bt if bt else (1000 if s["total"] and s["left"] == 0 else 0)
        speed = s["speed"]
        if speed > 0 and cur:
            eta = (bt - bd) / speed if bt > bd else 0
            self.speed_lbl.configure(text=f"{human_bytes(speed)}/s   ~{human_time(eta)} left")
        else:
            self.speed_lbl.configure(text="")

        rows = self.ftree.get_children()
        if len(rows) != len(s["pairs"]):
            self.ftree.delete(*rows)
            rows = [self.ftree.insert("", "end") for _ in s["pairs"]]
        for item, p in zip(rows, s["pairs"]):
            prog = f"{p['done']}/{p['total']}" if p["total"] else "-"
            self.ftree.item(item, values=(p["local"], p["drive"], p["mode"], p["status"],
                                          prog, p["last"]))

        if s["events"] != self.last_events:
            self.last_events = s["events"]
            self.atree.delete(*self.atree.get_children())
            for t, kind, text, folder in s["events"]:
                self.atree.insert("", "end", values=(t, EVENT_LABELS.get(kind, kind), text, folder),
                                  tags=(kind,))
