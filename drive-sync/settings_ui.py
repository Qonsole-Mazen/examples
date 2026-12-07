"""
Settings window for Drive Sync (Tkinter, built into Python).

- List of sync pairs: local folder -> Drive folder (add / edit / remove).
- Drive folder picker: browse My Drive and Shared drives, create a new folder.
- Interval, delete-on-Drive and start-with-Windows options.
"""
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from pathlib import Path

FOLDER_MIME = "application/vnd.google-apps.folder"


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
        item = self.tree.insert(parent, "end", text="📁 " + name, open=open_)
        self.nodes[item] = folder_id
        self.tree.insert(item, "end", text="loading...")  # placeholder
        if open_:
            self.load_children(item)
        return item

    def load_children(self, item):
        kids = self.tree.get_children(item)
        if len(kids) == 1 and kids[0] not in self.nodes:  # still has placeholder
            self.tree.delete(kids[0])
            self.config(cursor="watch"); self.update()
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
            parts.append(self.tree.item(item, "text")[2:])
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
        self.tree.selection_set(new); self.tree.focus(new); self.tree.see(new)

    def select(self):
        item = self.tree.focus()
        if item not in self.nodes:
            messagebox.showinfo("Drive", "Select a folder.", parent=self)
            return
        self.result = (self.nodes[item], self.path_of(item))
        self.destroy()


# ---------------- Settings window ----------------
class SettingsWindow:
    """Edit cfg in place. open() returns True if the user pressed Save."""

    def __init__(self, cfg: dict, get_service, first_run=False):
        self.cfg = cfg
        self.get_service = get_service
        self.svc = None
        self.pairs = [dict(p) for p in cfg.get("pairs", [])]
        self.saved = False

        self.root = tk.Tk()
        self.root.title("Drive Sync - Welcome" if first_run else "Drive Sync - Settings")
        self.root.geometry("720x420")
        self.root.attributes("-topmost", True)
        self.root.after(500, lambda: self.root.attributes("-topmost", False))
        self.root.protocol("WM_DELETE_WINDOW", self.root.destroy)

        if first_run:
            ttk.Label(self.root, text="Add the folders you want to sync: choose a local folder, "
                                      "then where it goes on Google Drive.",
                      wraplength=680).pack(anchor="w", padx=10, pady=(10, 0))

        frm = ttk.Frame(self.root)
        frm.pack(fill="both", expand=True, padx=10, pady=10)
        self.tv = ttk.Treeview(frm, columns=("local", "drive"), show="headings", selectmode="browse")
        self.tv.heading("local", text="Local folder")
        self.tv.heading("drive", text="Google Drive folder")
        self.tv.column("local", width=340)
        self.tv.column("drive", width=340)
        self.tv.pack(side="left", fill="both", expand=True)
        self.tv.bind("<Double-1>", lambda e: self.edit())

        btns = ttk.Frame(frm)
        btns.pack(side="left", fill="y", padx=(8, 0))
        ttk.Button(btns, text="Add...", command=self.add).pack(fill="x")
        ttk.Button(btns, text="Edit...", command=self.edit).pack(fill="x", pady=4)
        ttk.Button(btns, text="Remove", command=self.remove).pack(fill="x")

        opts = ttk.Frame(self.root)
        opts.pack(fill="x", padx=10)
        ttk.Label(opts, text="Check for changes every").pack(side="left")
        self.interval = tk.IntVar(value=cfg.get("interval", 60))
        ttk.Spinbox(opts, from_=10, to=86400, increment=10, width=7,
                    textvariable=self.interval).pack(side="left", padx=4)
        ttk.Label(opts, text="seconds").pack(side="left")

        self.delete = tk.BooleanVar(value=cfg.get("delete", False))
        self.autostart = tk.BooleanVar(value=cfg.get("autostart", True))
        ttk.Checkbutton(self.root, text="When I delete a file locally, move it to Trash on Drive",
                        variable=self.delete).pack(anchor="w", padx=10, pady=(6, 0))
        ttk.Checkbutton(self.root, text="Start with Windows",
                        variable=self.autostart).pack(anchor="w", padx=10)

        bottom = ttk.Frame(self.root)
        bottom.pack(fill="x", padx=10, pady=10)
        ttk.Button(bottom, text="Save", command=self.save).pack(side="right")
        ttk.Button(bottom, text="Cancel", command=self.root.destroy).pack(side="right", padx=6)
        self.refresh()

    # ----- helpers -----
    def service(self):
        """Connect to Drive without freezing the window (sign-in happens in the browser)."""
        if self.svc is not None:
            return self.svc
        result = {}

        def work():
            try:
                result["svc"] = self.get_service()
            except BaseException as e:
                result["err"] = e

        t = threading.Thread(target=work, daemon=True)
        t.start()

        dlg = tk.Toplevel(self.root)
        dlg.title("Google sign-in")
        dlg.transient(self.root)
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
            self.root.update()
            time.sleep(0.05)
        dlg.destroy()

        if cancelled.get():
            return None
        if "err" in result:
            messagebox.showerror("Google sign-in",
                                 f"Could not connect to Google Drive:\n{result['err']}",
                                 parent=self.root)
            return None
        self.svc = result["svc"]
        return self.svc

    def refresh(self):
        self.tv.delete(*self.tv.get_children())
        for i, p in enumerate(self.pairs):
            self.tv.insert("", "end", iid=str(i), values=(p["local"], p["drive_name"]))

    def pick(self, pair=None):
        local = filedialog.askdirectory(
            parent=self.root, title="Choose the local folder",
            initialdir=(pair or {}).get("local") or str(Path.home()))
        if not local:
            if not pair:
                return None
            local = pair["local"]
        svc = self.service()
        if not svc:
            return None
        picker = DriveFolderPicker(self.root, svc)
        self.root.wait_window(picker)
        if picker.result:
            drive_id, drive_name = picker.result
        elif pair:
            drive_id, drive_name = pair["drive_id"], pair["drive_name"]
        else:
            return None
        return {"local": str(Path(local)), "drive_id": drive_id, "drive_name": drive_name}

    # ----- buttons -----
    def add(self):
        p = self.pick()
        if p:
            if any(x["local"] == p["local"] and x["drive_id"] == p["drive_id"] for x in self.pairs):
                messagebox.showinfo("Drive Sync", "This pair is already in the list.", parent=self.root)
                return
            self.pairs.append(p)
            self.refresh()

    def edit(self):
        sel = self.tv.selection()
        if not sel:
            return
        i = int(sel[0])
        p = self.pick(self.pairs[i])
        if p:
            self.pairs[i] = p
            self.refresh()

    def remove(self):
        sel = self.tv.selection()
        if sel and messagebox.askyesno("Remove", "Stop syncing this folder?\n"
                                       "(Nothing is deleted from Drive.)", parent=self.root):
            del self.pairs[int(sel[0])]
            self.refresh()

    def save(self):
        if not self.pairs:
            messagebox.showwarning("Drive Sync", "Add at least one folder.", parent=self.root)
            return
        try:
            interval = max(10, int(self.interval.get()))
        except (tk.TclError, ValueError):
            interval = 60
        self.cfg.update(pairs=self.pairs, interval=interval,
                        delete=self.delete.get(), autostart=self.autostart.get())
        self.saved = True
        self.root.destroy()

    def open(self) -> bool:
        self.root.mainloop()
        return self.saved
