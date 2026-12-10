"""
Settings window for Drive Sync (Tkinter, built into Python).

Tabs:
- Folders : list of sync pairs (local folder <-> Drive folder, upload-only or two-way).
- Sync    : check interval, instant sync, deletions, start with Windows.
- Limits  : speed limits, max file size, excluded files, sync schedule.

All windows are Toplevels of a hidden root owned by the UI thread (see dashboard_ui.UIHost).
"""
import re
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

FOLDER_MIME = "application/vnd.google-apps.folder"
MODES = {"upload": "Upload only (computer -> Drive)",
         "two_way": "Two-way (computer <-> Drive)"}
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def bring_to_front(win):
    win.lift()
    win.attributes("-topmost", True)
    win.after(600, lambda: win.attributes("-topmost", False))
    win.focus_force()


# ---------------- Drive helpers ----------------
def list_folders(svc, parent_id):
    out, token = [], None
    while True:
        r = svc.files().list(
            q=f"'{parent_id}' in parents and mimeType = '{FOLDER_MIME}' and trashed = false",
            fields="nextPageToken, files(id, name)", orderBy="name", pageSize=200,
            pageToken=token, corpora="allDrives",
            supportsAllDrives=True, includeItemsFromAllDrives=True).execute()
        out += r.get("files", [])
        token = r.get("nextPageToken")
        if not token:
            return out


def list_shared_drives(svc):
    try:
        return svc.drives().list(pageSize=100, fields="drives(id, name)").execute().get("drives", [])
    except Exception:
        return []


# ---------------- Drive folder picker ----------------
class DriveFolderPicker(tk.Toplevel):
    """Modal dialog. After wait_window(), .result = (folder_id, folder_path) or None."""

    def __init__(self, master, svc):
        super().__init__(master)
        self.svc = svc
        self.result = None
        self.nodes = {}  # tree item -> drive folder id
        self.title("Choose a Google Drive folder")
        self.geometry("460x480")
        self.transient(master)
        self.grab_set()

        self.tree = ttk.Treeview(self, show="tree", selectmode="browse")
        sb = ttk.Scrollbar(self, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=0, column=0, columnspan=3, sticky="nsew", padx=(8, 0), pady=8)
        sb.grid(row=0, column=3, sticky="ns", pady=8, padx=(0, 8))
        ttk.Button(self, text="New folder...", command=self.new_folder).grid(
            row=1, column=0, sticky="w", padx=8, pady=(0, 8))
        ttk.Button(self, text="Cancel", command=self.destroy).grid(row=1, column=1, sticky="e", pady=(0, 8))
        ttk.Button(self, text="Select", command=self.select).grid(row=1, column=2, sticky="e", padx=8, pady=(0, 8))
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        self.tree.bind("<<TreeviewOpen>>", self.on_open)
        self.tree.bind("<Double-1>", lambda e: self.select())
        self.add_node("", "root", "My Drive", open_=True)
        for d in list_shared_drives(svc):
            self.add_node("", d["id"], f"[Shared] {d['name']}")

    def add_node(self, parent, folder_id, name, open_=False):
        item = self.tree.insert(parent, "end", text=name, open=open_)
        self.nodes[item] = folder_id
        self.tree.insert(item, "end", text="loading...")  # placeholder
        if open_:
            self.load_children(item)
        return item

    def load_children(self, item):
        kids = self.tree.get_children(item)
        if len(kids) == 1 and kids[0] not in self.nodes:  # still has placeholder
            self.tree.delete(kids[0])
            self.config(cursor="watch")
            self.update()
            try:
                for f in list_folders(self.svc, self.nodes[item]):
                    self.add_node(item, f["id"], f["name"])
            except Exception as e:
                messagebox.showerror("Drive", f"Could not list folders:\n{e}", parent=self)
            finally:
                self.config(cursor="")

    def on_open(self, _):
        self.load_children(self.tree.focus())

    def path_of(self, item):
        parts = []
        while item:
            parts.append(self.tree.item(item, "text"))
            item = self.tree.parent(item)
        return "/".join(reversed(parts))

    def new_folder(self):
        item = self.tree.focus()
        if item not in self.nodes:
            messagebox.showinfo("Drive", "Select the parent folder first.", parent=self)
            return
        name = simpledialog.askstring("New folder", "Folder name:", parent=self)
        if not name:
            return
        f = self.svc.files().create(
            body={"name": name, "mimeType": FOLDER_MIME, "parents": [self.nodes[item]]},
            fields="id", supportsAllDrives=True).execute()
        self.load_children(item)
        new = self.add_node(item, f["id"], name)
        self.tree.item(item, open=True)
        self.tree.selection_set(new)
        self.tree.focus(new)
        self.tree.see(new)

    def select(self):
        item = self.tree.focus()
        if item not in self.nodes:
            messagebox.showinfo("Drive", "Select a folder.", parent=self)
            return
        self.result = (self.nodes[item], self.path_of(item))
        self.destroy()


# ---------------- one sync pair ----------------
class PairDialog(tk.Toplevel):
    """Add / edit one pair. After wait_window(), .result = pair dict or None."""

    def __init__(self, settings, pair=None):
        super().__init__(settings)
        pair = pair or {}
        self.settings = settings
        self.result = None
        self.drive_id = pair.get("drive_id")
        self.local = tk.StringVar(value=pair.get("local", ""))
        self.drive_name = tk.StringVar(value=pair.get("drive_name", ""))
        self.mode = tk.StringVar(value=pair.get("mode", "upload"))
        self.title("Edit folder" if pair else "Add folder")
        self.resizable(False, False)
        self.transient(settings)
        self.grab_set()

        f = ttk.Frame(self, padding=14)
        f.pack(fill="both", expand=True)
        ttk.Label(f, text="Folder on this computer:").grid(row=0, column=0, sticky="w")
        ttk.Entry(f, textvariable=self.local, width=52, state="readonly").grid(row=1, column=0, sticky="we")
        ttk.Button(f, text="Browse...", command=self.browse_local).grid(row=1, column=1, padx=(6, 0))
        ttk.Label(f, text="Folder on Google Drive:").grid(row=2, column=0, sticky="w", pady=(10, 0))
        ttk.Entry(f, textvariable=self.drive_name, width=52, state="readonly").grid(row=3, column=0, sticky="we")
        ttk.Button(f, text="Choose...", command=self.choose_drive).grid(row=3, column=1, padx=(6, 0))
        ttk.Label(f, text="Sync mode:").grid(row=4, column=0, sticky="w", pady=(10, 0))
        for i, (key, label) in enumerate(MODES.items()):
            ttk.Radiobutton(f, text=label, value=key, variable=self.mode).grid(
                row=5 + i, column=0, columnspan=2, sticky="w")
        ttk.Label(f, foreground="#666", wraplength=440, text=(
            "Two-way: files added or edited on Drive are downloaded to this computer too. "
            "If the same file is edited on both sides, both versions are kept.")).grid(
            row=7, column=0, columnspan=2, sticky="w", pady=(4, 0))
        b = ttk.Frame(f)
        b.grid(row=8, column=0, columnspan=2, sticky="e", pady=(14, 0))
        ttk.Button(b, text="Cancel", command=self.destroy).pack(side="left", padx=6)
        ttk.Button(b, text="OK", command=self.ok).pack(side="left")
        bring_to_front(self)

    def browse_local(self):
        d = filedialog.askdirectory(parent=self, title="Choose the folder on this computer",
                                    initialdir=self.local.get() or str(Path.home()))
        if d:
            self.local.set(str(Path(d)))

    def choose_drive(self):
        svc = self.settings.service(self)
        if not svc:
            return
        picker = DriveFolderPicker(self, svc)
        self.wait_window(picker)
        self.grab_set()
        if picker.result:
            self.drive_id, name = picker.result
            self.drive_name.set(name)

    def ok(self):
        if not self.local.get() or not self.drive_id:
            messagebox.showwarning("Drive Sync", "Choose both folders.", parent=self)
            return
        self.result = {"local": self.local.get(), "drive_id": self.drive_id,
                       "drive_name": self.drive_name.get(), "mode": self.mode.get()}
        self.destroy()


# ---------------- Settings window ----------------
class SettingsWindow(tk.Toplevel):
    """Edits cfg in place on Save. Calls on_done(saved: bool) when closed."""

    def __init__(self, master, cfg: dict, get_service, on_done=None, first_run=False):
        super().__init__(master)
        self.cfg = cfg
        self.get_service = get_service
        self.on_done = on_done
        self.svc = None
        self.pairs = [dict(p) for p in cfg.get("pairs", [])]
        self.title("Drive Sync - Welcome" if first_run else "Drive Sync - Settings")
        self.geometry("760x500")
        self.minsize(640, 440)
        self.protocol("WM_DELETE_WINDOW", lambda: self.finish(False))

        if first_run:
            ttk.Label(self, wraplength=720, text=(
                "Welcome! Add the folders you want to sync: for each one choose a folder on "
                "this computer, where it goes on Google Drive, and the sync mode. "
                "Then press Save.")).pack(anchor="w", padx=12, pady=(12, 0))

        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=12, pady=10)
        nb.add(self._folders_tab(nb), text="Folders")
        nb.add(self._sync_tab(nb), text="Sync")
        nb.add(self._limits_tab(nb), text="Limits & schedule")

        bottom = ttk.Frame(self)
        bottom.pack(fill="x", padx=12, pady=(0, 12))
        ttk.Button(bottom, text="Save", command=self.save).pack(side="right")
        ttk.Button(bottom, text="Cancel", command=lambda: self.finish(False)).pack(side="right", padx=6)
        self.refresh()
        bring_to_front(self)

    # ----- tabs -----
    def _folders_tab(self, nb):
        frm = ttk.Frame(nb, padding=8)
        self.tv = ttk.Treeview(frm, columns=("local", "drive", "mode"), show="headings",
                               selectmode="browse")
        for col, text, w in (("local", "Folder on this computer", 280),
                             ("drive", "Folder on Google Drive", 260), ("mode", "Mode", 110)):
            self.tv.heading(col, text=text)
            self.tv.column(col, width=w)
        self.tv.pack(side="left", fill="both", expand=True)
        self.tv.bind("<Double-1>", lambda e: self.edit())
        btns = ttk.Frame(frm)
        btns.pack(side="left", fill="y", padx=(8, 0))
        ttk.Button(btns, text="Add...", command=self.add).pack(fill="x")
        ttk.Button(btns, text="Edit...", command=self.edit).pack(fill="x", pady=4)
        ttk.Button(btns, text="Remove", command=self.remove).pack(fill="x")
        return frm

    def _sync_tab(self, nb):
        c = self.cfg
        frm = ttk.Frame(nb, padding=12)
        self.realtime = tk.BooleanVar(value=c.get("realtime", True))
        ttk.Checkbutton(frm, text="Sync changes instantly (watch the folders for changes)",
                        variable=self.realtime).pack(anchor="w")
        row = ttk.Frame(frm)
        row.pack(anchor="w", pady=(10, 0))
        ttk.Label(row, text="Check Google Drive and rescan folders every").pack(side="left")
        self.interval = tk.StringVar(value=str(c.get("interval", 60)))
        ttk.Spinbox(row, from_=10, to=86400, increment=10, width=7,
                    textvariable=self.interval).pack(side="left", padx=4)
        ttk.Label(row, text="seconds").pack(side="left")
        self.delete = tk.BooleanVar(value=c.get("delete", False))
        ttk.Checkbutton(frm, variable=self.delete, text=(
            "Sync deletions (deleted files go to Drive Trash / Windows Recycle Bin)")).pack(
            anchor="w", pady=(10, 0))
        ttk.Label(frm, foreground="#666", wraplength=640, text=(
            "With two-way sync and this option off, a file you delete on one side "
            "is copied back from the other side.")).pack(anchor="w", padx=(22, 0))
        self.autostart = tk.BooleanVar(value=c.get("autostart", True))
        ttk.Checkbutton(frm, text="Start with Windows", variable=self.autostart).pack(
            anchor="w", pady=(10, 0))
        return frm

    def _limits_tab(self, nb):
        c = self.cfg
        frm = ttk.Frame(nb, padding=12)
        grid = ttk.Frame(frm)
        grid.pack(anchor="w")
        self.up_kbps = tk.StringVar(value=str(c.get("upload_kbps", 0)))
        self.down_kbps = tk.StringVar(value=str(c.get("download_kbps", 0)))
        self.max_mb = tk.StringVar(value=str(c.get("max_size_mb", 0)))
        for r, (label, var, unit) in enumerate((
                ("Upload speed limit", self.up_kbps, "KB/s  (0 = unlimited)"),
                ("Download speed limit", self.down_kbps, "KB/s  (0 = unlimited)"),
                ("Skip files bigger than", self.max_mb, "MB  (0 = no limit)"))):
            ttk.Label(grid, text=label).grid(row=r, column=0, sticky="w", pady=2)
            ttk.Entry(grid, textvariable=var, width=9).grid(row=r, column=1, padx=6)
            ttk.Label(grid, text=unit).grid(row=r, column=2, sticky="w")

        sc = c.get("schedule") or {}
        self.sched_on = tk.BooleanVar(value=sc.get("enabled", False))
        self.sched_start = tk.StringVar(value=sc.get("start", "00:00"))
        self.sched_end = tk.StringVar(value=sc.get("end", "08:00"))
        row = ttk.Frame(frm)
        row.pack(anchor="w", pady=(12, 0))
        ttk.Checkbutton(row, text="Only sync between", variable=self.sched_on).pack(side="left")
        ttk.Entry(row, textvariable=self.sched_start, width=6).pack(side="left", padx=4)
        ttk.Label(row, text="and").pack(side="left")
        ttk.Entry(row, textvariable=self.sched_end, width=6).pack(side="left", padx=4)
        ttk.Label(row, text="(24h, e.g. 23:00 and 07:00)").pack(side="left")

        ttk.Label(frm, text="Don't sync these (one per line; * matches anything, "
                            "a name matches files and folders):").pack(anchor="w", pady=(12, 2))
        self.excludes = tk.Text(frm, height=7, width=50)
        self.excludes.insert("1.0", "\n".join(c.get("excludes", [])))
        self.excludes.pack(anchor="w", fill="x")
        return frm

    # ----- Google sign-in -----
    def service(self, parent=None):
        """Connect to Drive without freezing the window (sign-in happens in the browser)."""
        if self.svc is not None:
            return self.svc
        parent = parent or self
        result = {}

        def work():
            try:
                result["svc"] = self.get_service()
            except BaseException as e:
                result["err"] = e

        t = threading.Thread(target=work, daemon=True)
        t.start()
        dlg = tk.Toplevel(parent)
        dlg.title("Google sign-in")
        dlg.transient(parent)
        dlg.resizable(False, False)
        ttk.Label(dlg, padding=16, wraplength=360, text=(
            "Sign in to Google in your browser and allow access.\n\n"
            "If Google shows 'Access blocked', add your e-mail as a Test user "
            "(or publish the app) in Google Cloud, then try again.")).pack()
        cancelled = tk.BooleanVar(value=False)
        ttk.Button(dlg, text="Cancel", command=lambda: cancelled.set(True)).pack(pady=(0, 12))
        dlg.protocol("WM_DELETE_WINDOW", lambda: cancelled.set(True))
        dlg.grab_set()
        while t.is_alive() and not cancelled.get():
            self.update()
            time.sleep(0.05)
        dlg.destroy()
        if isinstance(parent, PairDialog):
            parent.grab_set()
        if cancelled.get():
            return None
        if "err" in result:
            messagebox.showerror("Google sign-in",
                                 f"Could not connect to Google Drive:\n{result['err']}", parent=parent)
            return None
        self.svc = result["svc"]
        return self.svc

    # ----- folder list -----
    def refresh(self):
        self.tv.delete(*self.tv.get_children())
        for i, p in enumerate(self.pairs):
            self.tv.insert("", "end", iid=str(i), values=(
                p["local"], p["drive_name"], "Two-way" if p.get("mode") == "two_way" else "Upload"))

    def _edit_pair(self, index=None):
        dlg = PairDialog(self, self.pairs[index] if index is not None else None)
        self.wait_window(dlg)
        p = dlg.result
        if not p:
            return
        for j, x in enumerate(self.pairs):
            if j == index:
                continue
            if x["local"] == p["local"] and x["drive_id"] == p["drive_id"]:
                messagebox.showinfo("Drive Sync", "This pair is already in the list.", parent=self)
                return
            a, b = Path(x["local"]), Path(p["local"])
            if a == b or a in b.parents or b in a.parents:
                if not messagebox.askyesno("Drive Sync", (
                        f"This folder overlaps with:\n{x['local']}\n\n"
                        "Files in the overlap will be synced twice. Continue?"), parent=self):
                    return
        if index is None:
            self.pairs.append(p)
        else:
            self.pairs[index] = p
        self.refresh()

    def add(self):
        self._edit_pair()

    def edit(self):
        sel = self.tv.selection()
        if sel:
            self._edit_pair(int(sel[0]))

    def remove(self):
        sel = self.tv.selection()
        if sel and messagebox.askyesno("Remove", "Stop syncing this folder?\n"
                                       "(Nothing is deleted from your computer or Drive.)", parent=self):
            del self.pairs[int(sel[0])]
            self.refresh()

    # ----- save -----
    def _number(self, var, name, lo=0):
        try:
            v = float(var.get())
            if v < lo:
                raise ValueError
            return int(v) if v == int(v) else v
        except ValueError:
            messagebox.showwarning("Drive Sync", f"'{name}' must be a number >= {lo}.", parent=self)
            return None

    def save(self):
        if not self.pairs:
            messagebox.showwarning("Drive Sync", "Add at least one folder.", parent=self)
            return
        nums = [self._number(self.interval, "Check every", 10),
                self._number(self.up_kbps, "Upload speed limit"),
                self._number(self.down_kbps, "Download speed limit"),
                self._number(self.max_mb, "Skip files bigger than")]
        if None in nums:
            return
        start, end = self.sched_start.get().strip(), self.sched_end.get().strip()
        if self.sched_on.get() and not (TIME_RE.match(start) and TIME_RE.match(end)):
            messagebox.showwarning("Drive Sync", "Schedule times must look like 23:00.", parent=self)
            return
        excludes = [x.strip() for x in self.excludes.get("1.0", "end").splitlines() if x.strip()]
        self.cfg.update(
            pairs=self.pairs, interval=nums[0], upload_kbps=nums[1], download_kbps=nums[2],
            max_size_mb=nums[3], realtime=self.realtime.get(), delete=self.delete.get(),
            autostart=self.autostart.get(), excludes=excludes,
            schedule={"enabled": self.sched_on.get(), "start": start, "end": end})
        self.finish(True)

    def finish(self, saved):
        self.destroy()
        if self.on_done:
            self.on_done(saved)
