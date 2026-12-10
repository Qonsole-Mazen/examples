#!/usr/bin/env python3
"""
Sync local folders with Google Drive folders.

Modes:
- upload  : computer -> Drive (new files uploaded, edited files replaced in place).
- two_way : computer <-> Drive (changes on either side are copied to the other).

Features:
- Never duplicates files; edited files keep the same Drive file (same link).
- Conflicts (same file edited on both sides) keep both copies.
- Optional deletion sync (to Drive Trash / Windows Recycle Bin).
- Exclude patterns, max file size, upload/download speed limits.
- Safety: a pass that would delete too many files at once skips the deletions.

CLI usage:
    uv run drive_sync.py --local "D:/MyFiles" --drive-folder <FOLDER_ID>
    uv run drive_sync.py --local ./data --drive-folder <ID> --two-way --interval 60 --delete
"""
import argparse
import fnmatch
import hashlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

SCOPES = ["https://www.googleapis.com/auth/drive"]
FOLDER_MIME = "application/vnd.google-apps.folder"
GOOGLE_APPS = "application/vnd.google-apps."  # Docs/Sheets/shortcuts: cannot be downloaded as files
CHUNK = 1024 * 1024                            # transfer chunk (multiple of 256 KB)
TMP_SUFFIX = ".drivesync-tmp"                  # partial downloads
BASE_DIR = Path(__file__).resolve().parent
DEFAULT_EXCLUDES = ["*.tmp", "~$*", ".*", "*.part", "*.crdownload",
                    "Thumbs.db", "desktop.ini", "node_modules", "__pycache__"]
MASS_DELETE_MIN = 20       # guard: never delete >= this many files ...
MASS_DELETE_RATIO = 0.5    # ... when that is more than half of the synced files
TRANSFER_KINDS = ("push", "pull", "both")

log = logging.getLogger("drive_sync")


# ---------- auth ----------
def get_service(creds_file: Path, token_file: Path, login_timeout: int = 300):
    creds = None
    if token_file.exists():
        creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(str(creds_file), SCOPES)
            creds = flow.run_local_server(port=0, timeout_seconds=login_timeout)
            if not creds or not creds.valid:
                raise RuntimeError("Google sign-in was not completed.")
        token_file.write_text(creds.to_json())
    return build("drive", "v3", credentials=creds, cache_discovery=False)


# ---------- helpers ----------
def md5_of(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def q_escape(name: str) -> str:
    return name.replace("\\", "\\\\").replace("'", "\\'")


def rkey(meta: dict) -> Optional[str]:
    """Version key of a Drive file: its md5, or its modified time if Drive has no md5."""
    return meta.get("md5") or meta.get("mtime")


def to_meta(f: dict) -> dict:
    return {"id": f["id"], "md5": f.get("md5Checksum"), "size": int(f.get("size") or 0),
            "mtime": f.get("modifiedTime")}


def parse_time(s: str) -> Optional[float]:
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


class Cancelled(Exception):
    """Raised by Hooks.check() to stop a pass."""


class Throttle:
    """Speed limit shared by all transfers in one direction (0 = unlimited)."""

    def __init__(self, kbps: float = 0):
        self.rate = max(kbps, 0) * 1024
        self.next = 0.0
        self.lock = threading.Lock()

    def consume(self, nbytes: int, check=None):
        if self.rate <= 0 or nbytes <= 0:
            return
        with self.lock:
            now = time.monotonic()
            self.next = max(self.next, now) + nbytes / self.rate
            wait = self.next - now
        end = time.monotonic() + wait
        while (left := end - time.monotonic()) > 0:
            if check:
                check()
            time.sleep(min(left, 0.5))


class Hooks:
    """Callbacks used by DriveSync.execute(). Override what you need."""

    def progress(self, stats: dict): ...
    def transferred(self, nbytes: int): ...
    def event(self, kind: str, text: str): ...
    def check(self): ...  # may block (pause) or raise Cancelled (stop)


@dataclass
class SyncOptions:
    mode: str = "upload"                     # "upload" or "two_way"
    delete: bool = False                     # sync deletions
    excludes: list = field(default_factory=lambda: list(DEFAULT_EXCLUDES))
    max_size_mb: float = 0                   # 0 = no limit
    up: Throttle = field(default_factory=Throttle)
    down: Throttle = field(default_factory=Throttle)


@dataclass
class Action:
    kind: str                 # push | pull | both | del_remote | del_local | forget
    rel: str
    size: int = 0
    rem: Optional[dict] = None


@dataclass
class Plan:
    actions: list = field(default_factory=list)
    deferred: int = 0         # files still being written; retried soon
    warning: str = ""


class DriveSync:
    def __init__(self, service, local_root: Path, drive_root: str,
                 state_file: Path, opts: Optional[SyncOptions] = None):
        self.svc = service
        self.local_root = Path(local_root)
        self.drive_root = drive_root
        self.state_file = state_file
        self.opts = opts or SyncOptions()
        self.patterns = [p.strip().strip("/\\").lower() for p in self.opts.excludes if p.strip()]
        self.max_bytes = int(self.opts.max_size_mb * 1024 * 1024)
        self.folder_ids = {"": drive_root}   # rel dir -> Drive folder id
        self.remote = None                   # two-way: rel -> meta (cached Drive listing)
        self.known_ids = set()
        self.touched = {}                    # ids we changed -> version key ("*" = any)
        self.drive_id = None                 # shared drive id ("" = My Drive)
        self.changes_token = None
        self._last_save = 0.0
        self._load_state()

    # ----- state -----
    def _load_state(self):
        self.state = {}
        if self.state_file.exists():
            try:
                data = json.loads(self.state_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                log.warning("state file unreadable, starting fresh: %s", self.state_file)
                return
            if data.get("drive_root") == self.drive_root and \
               data.get("local_root") == str(self.local_root):
                self.state = data.get("files", {})
                self.drive_id = data.get("drive_id")

    def _save_state(self, force=False):
        if not force and time.monotonic() - self._last_save < 2:
            return
        self._last_save = time.monotonic()
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "drive_root": self.drive_root,
            "local_root": str(self.local_root),
            "drive_id": self.drive_id,
            "files": self.state,
        }, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.state_file)

    def _record(self, rel, file_id, md5, st, meta):
        self.state[rel] = {"id": file_id, "md5": md5, "mtime": st.st_mtime,
                           "size": st.st_size, "rmd5": rkey(meta)}
        if self.remote is not None:
            self.remote[rel] = meta
        self.known_ids.add(file_id)
        self.touched[file_id] = rkey(meta)

    def _forget(self, rel):
        self.state.pop(rel, None)
        if self.remote is not None:
            self.remote.pop(rel, None)

    # ----- filters -----
    def excluded(self, rel: str) -> bool:
        rel_l = rel.lower()
        if rel_l.endswith(TMP_SUFFIX):
            return True
        parts = rel_l.split("/")
        for pat in self.patterns:
            if fnmatch.fnmatchcase(rel_l, pat) or any(fnmatch.fnmatchcase(p, pat) for p in parts):
                return True
        return False

    def too_big(self, size: int) -> bool:
        return bool(self.max_bytes) and size > self.max_bytes

    # ----- local -----
    def scan_local(self) -> dict:
        """rel -> os.stat_result for every syncable local file."""
        out = {}
        for dirpath, dirnames, filenames in os.walk(self.local_root):
            base = os.path.relpath(dirpath, self.local_root).replace("\\", "/")
            base = "" if base == "." else base + "/"
            dirnames[:] = [d for d in dirnames if not self.excluded(base + d)]
            for fn in filenames:
                rel = base + fn
                if self.excluded(rel):
                    continue
                try:
                    st = os.stat(os.path.join(dirpath, fn))
                except OSError:
                    continue
                if not self.too_big(st.st_size):
                    out[rel] = st
        return out

    # ----- Drive -----
    def _find(self, name: str, parent: str, folder: bool):
        mime = f"mimeType = '{FOLDER_MIME}'" if folder else f"mimeType != '{FOLDER_MIME}'"
        q = f"name = '{q_escape(name)}' and '{parent}' in parents and {mime} and trashed = false"
        res = self.svc.files().list(
            q=q, fields="files(id, md5Checksum, size, modifiedTime)", pageSize=10,
            supportsAllDrives=True, includeItemsFromAllDrives=True).execute()
        files = res.get("files", [])
        return files[0] if files else None

    def _folder_id(self, rel_dir: str) -> str:
        """Drive folder id for a relative dir, created if needed."""
        if rel_dir in self.folder_ids:
            return self.folder_ids[rel_dir]
        parent_rel, _, name = rel_dir.rpartition("/")
        parent_id = self._folder_id(parent_rel)
        found = self._find(name, parent_id, folder=True)
        if found:
            fid = found["id"]
        else:
            fid = self.svc.files().create(
                body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]},
                fields="id", supportsAllDrives=True).execute()["id"]
            log.info("created folder on Drive: %s", rel_dir)
        self.folder_ids[rel_dir] = fid
        self.known_ids.add(fid)
        self.touched[fid] = "*"
        return fid

    def list_remote(self):
        """Full listing of the Drive folder tree (two-way mode)."""
        remote, folders = {}, {"": self.drive_root}
        todo, skipped_docs = [("", self.drive_root)], 0
        while todo:
            rel_dir, fid = todo.pop()
            token = None
            while True:
                r = self.svc.files().list(
                    q=f"'{fid}' in parents and trashed = false",
                    fields="nextPageToken, files(id, name, mimeType, md5Checksum, size, modifiedTime)",
                    pageSize=1000, pageToken=token,
                    supportsAllDrives=True, includeItemsFromAllDrives=True).execute()
                for f in r.get("files", []):
                    name = f["name"]
                    if "/" in name or "\\" in name:
                        log.warning("skipping Drive item with a slash in its name: %s", name)
                        continue
                    rel = f"{rel_dir}/{name}" if rel_dir else name
                    if self.excluded(rel):
                        continue
                    if f["mimeType"] == FOLDER_MIME:
                        if rel not in folders:
                            folders[rel] = f["id"]
                            todo.append((rel, f["id"]))
                    elif f["mimeType"].startswith(GOOGLE_APPS):
                        skipped_docs += 1
                    elif rel in remote:
                        log.warning("duplicate name on Drive, using the first one: %s", rel)
                    elif not self.too_big(int(f.get("size") or 0)):
                        remote[rel] = to_meta(f)
                token = r.get("nextPageToken")
                if not token:
                    break
        if skipped_docs:
            log.info("skipped %d Google Docs/Sheets/Slides files (not downloadable as files)",
                     skipped_docs)
        self.remote = remote
        self.folder_ids = folders
        self.known_ids = {m["id"] for m in remote.values()} | set(folders.values())

    def _ensure_drive_id(self):
        if self.drive_id is None:
            meta = self.svc.files().get(fileId=self.drive_root, fields="driveId",
                                        supportsAllDrives=True).execute()
            self.drive_id = meta.get("driveId", "")

    def _changes_kwargs(self):
        kw = {"supportsAllDrives": True}
        if self.drive_id:
            kw.update(driveId=self.drive_id, includeItemsFromAllDrives=True)
        return kw

    def _start_token(self):
        return self.svc.changes().getStartPageToken(**self._changes_kwargs()).execute()["startPageToken"]

    def _remote_dirty(self) -> bool:
        """True when something inside our Drive folder changed since the last check
        (uses the Drive changes feed, so an idle check costs one small request)."""
        if self.remote is None or not self.changes_token:
            return True
        dirty, token = False, self.changes_token
        folder_ids = set(self.folder_ids.values())
        while token:
            r = self.svc.changes().list(
                pageToken=token, pageSize=1000, **self._changes_kwargs(),
                fields="nextPageToken, newStartPageToken, changes(fileId, removed, "
                       "file(parents, md5Checksum, modifiedTime, trashed))").execute()
            for c in r.get("changes", []):
                fid, f = c.get("fileId"), c.get("file") or {}
                mine = self.touched.get(fid)
                if mine == "*" or (mine and mine in (f.get("md5Checksum"), f.get("modifiedTime"))) \
                        or (mine == "TRASHED" and (c.get("removed") or f.get("trashed"))):
                    continue  # our own change
                if fid in self.known_ids or folder_ids & set(f.get("parents", [])):
                    dirty = True
            if r.get("newStartPageToken"):
                self.changes_token = r["newStartPageToken"]
                break
            token = r.get("nextPageToken")
        self.touched.clear()
        return dirty

    # ----- planning -----
    def plan(self) -> Plan:
        p = Plan()
        local = self.scan_local()
        remote = None
        if self.opts.mode == "two_way":
            self._ensure_drive_id()
            if self._remote_dirty():
                token = self._start_token()       # taken before listing: nothing is missed
                self.list_remote()
                self.changes_token = token
                self.touched.clear()
            remote = self.remote
        now = time.time()
        keys = set(local) | set(self.state) | (set(remote) if remote is not None else set())
        for rel in sorted(keys):
            st, rec = local.get(rel), self.state.get(rel)
            rem = remote.get(rel) if remote is not None else None
            lc = bool(st) and not (rec and rec["mtime"] == st.st_mtime and rec["size"] == st.st_size)
            if lc and now - st.st_mtime < 2:      # still being written: retry soon
                p.deferred += 1
                continue
            size = st.st_size if st else (rem or {}).get("size", 0)

            if remote is None:                    # ---- upload only ----
                if st:
                    if lc:
                        p.actions.append(Action("push", rel, size))
                elif rec:
                    gone = not (self.local_root / rel).exists()  # else: now excluded / too big
                    p.actions.append(Action("del_remote" if gone and self.opts.delete else "forget", rel))
                continue

            # ---- two-way ----
            rc = bool(rem) and not (rec and rkey(rem) == rec.get("rmd5", rec.get("md5")))
            if st and rem:
                if lc and rc:
                    p.actions.append(Action("both", rel, max(size, rem["size"]), rem))
                elif lc:
                    p.actions.append(Action("push", rel, size, rem))
                elif rc:
                    p.actions.append(Action("pull", rel, rem["size"], rem))
            elif st:   # missing on Drive
                if rec and not lc and self.opts.delete:
                    p.actions.append(Action("del_local", rel))
                else:
                    p.actions.append(Action("push", rel, size))
            elif rem:  # missing locally
                if rec and not rc and self.opts.delete:
                    p.actions.append(Action("del_remote", rel))
                else:
                    p.actions.append(Action("pull", rel, rem["size"], rem))
            elif rec:
                p.actions.append(Action("forget", rel))

        dels = [a for a in p.actions if a.kind in ("del_local", "del_remote")]
        if len(dels) >= MASS_DELETE_MIN and len(dels) > MASS_DELETE_RATIO * max(len(self.state), 1):
            p.actions = [a for a in p.actions if a.kind not in ("del_local", "del_remote")]
            p.warning = (f"Safety stop: {len(dels)} files would be deleted at once in "
                         f"{self.local_root.name}. Deletions skipped - check the folders.")
            log.warning(p.warning)
        return p

    # ----- execution -----
    @staticmethod
    def new_stats(plan: Plan) -> dict:
        return {"total": len(plan.actions), "done": 0,
                "bytes_total": sum(a.size for a in plan.actions if a.kind in TRANSFER_KINDS),
                "bytes_done": 0, "uploaded": 0, "updated": 0, "downloaded": 0, "deleted": 0,
                "conflicts": 0, "skipped": 0, "errors": 0, "current": "", "current_size": 0,
                "current_done": 0, "deferred": plan.deferred, "again": False}

    def execute(self, plan: Plan, hooks: Optional[Hooks] = None, stats: Optional[dict] = None) -> dict:
        hooks = hooks or Hooks()
        stats = stats if stats is not None else self.new_stats(plan)
        hooks.progress(stats)
        try:
            for a in plan.actions:
                hooks.check()
                before = stats["bytes_done"]
                stats.update(current=a.rel, current_size=a.size, current_done=0)
                hooks.progress(stats)
                try:
                    kind, note = getattr(self, "_do_" + a.kind)(a, hooks, stats)
                    if kind:
                        stats[kind] += 1
                        if kind != "skipped":
                            hooks.event(kind, note or a.rel)
                except (OSError, HttpError) as e:
                    stats["errors"] += 1
                    log.error("%s: %s", a.rel, e)
                    hooks.event("errors", f"{a.rel}: {e}")
                if a.kind in TRANSFER_KINDS:
                    stats["bytes_done"] = before + a.size
                stats["done"] += 1
                self._save_state()
                hooks.progress(stats)
        except Cancelled:
            pass
        finally:
            stats["current"] = ""
            stats["again"] = stats["again"] or stats["conflicts"] > 0
            self._save_state(force=True)
            hooks.progress(stats)
        return stats

    def _account(self, throttle, n, hooks, stats):
        if n <= 0:
            return
        stats["bytes_done"] += n
        stats["current_done"] += n
        hooks.transferred(n)
        hooks.progress(stats)
        throttle.consume(n, hooks.check)

    def _send(self, path: Path, hooks, stats, file_id=None, parent_id=None) -> dict:
        size = path.stat().st_size
        resumable = size > CHUNK
        media = MediaFileUpload(str(path), resumable=resumable, chunksize=CHUNK)
        fields = "id, md5Checksum, size, modifiedTime, trashed"
        if file_id:
            req = self.svc.files().update(fileId=file_id, media_body=media, fields=fields,
                                          supportsAllDrives=True)
        else:
            req = self.svc.files().create(body={"name": path.name, "parents": [parent_id]},
                                          media_body=media, fields=fields, supportsAllDrives=True)
        try:
            if not resumable:
                hooks.check()
                resp = req.execute(num_retries=3)
                self._account(self.opts.up, size, hooks, stats)
                return resp
            resp, sent = None, 0
            while resp is None:
                hooks.check()
                status, resp = req.next_chunk(num_retries=3)
                now_sent = size if resp is not None else status.resumable_progress
                self._account(self.opts.up, now_sent - sent, hooks, stats)
                sent = now_sent
            return resp
        finally:
            media.stream().close()

    def _fetch(self, rem: dict, dest: Path, hooks, stats):
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + TMP_SUFFIX)
        try:
            with open(tmp, "wb") as fh:
                if rem["size"] > 0:
                    req = self.svc.files().get_media(fileId=rem["id"], supportsAllDrives=True)
                    dl = MediaIoBaseDownload(fh, req, chunksize=CHUNK)
                    done, got = False, 0
                    while not done:
                        hooks.check()
                        status, done = dl.next_chunk(num_retries=3)
                        now_got = rem["size"] if done else status.resumable_progress
                        self._account(self.opts.down, now_got - got, hooks, stats)
                        got = now_got
            os.replace(tmp, dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        ts = parse_time(rem.get("mtime") or "")
        if ts:
            os.utime(dest, (ts, ts))

    # ----- actions: return (stats key or None, event text or None) -----
    def _do_push(self, a: Action, hooks, stats):
        path = self.local_root / a.rel
        st = path.stat()
        md5 = md5_of(path)
        rec = self.state.get(a.rel)
        parent_rel = a.rel.rpartition("/")[0]
        file_id, remote_ver = (a.rem["id"], rkey(a.rem)) if a.rem else (None, None)
        if self.opts.mode == "upload" and not file_id:
            if rec:
                file_id, remote_ver = rec["id"], rec.get("rmd5", rec["md5"])
            else:  # not synced before: reuse a same-named file on Drive (no duplicates)
                existing = self._find(path.name, self._folder_id(parent_rel), folder=False)
                if existing:
                    file_id, remote_ver = existing["id"], existing.get("md5Checksum")
        if file_id and md5 == remote_ver:
            self._record(a.rel, file_id, md5, st, a.rem or {"id": file_id, "md5": md5})
            return "skipped", None

        kind = "updated" if file_id else "uploaded"
        resp = None
        if file_id:
            try:
                resp = self._send(path, hooks, stats, file_id=file_id)
                if resp.get("trashed"):  # file was in Drive's trash: upload a fresh one
                    resp = None
            except HttpError as e:
                if e.resp.status != 404:
                    raise
            if resp is None:
                kind = "uploaded"
        if resp is None:
            try:
                resp = self._send(path, hooks, stats, parent_id=self._folder_id(parent_rel))
            except HttpError as e:
                if e.resp.status != 404:
                    raise
                self.folder_ids = {"": self.drive_root}  # a Drive folder was deleted: rebuild
                resp = self._send(path, hooks, stats, parent_id=self._folder_id(parent_rel))
        self._record(a.rel, resp["id"], md5, st, to_meta(resp))
        return kind, None

    def _do_pull(self, a: Action, hooks, stats):
        path = self.local_root / a.rel
        if path.exists() and a.rem["md5"] and md5_of(path) == a.rem["md5"]:
            self._record(a.rel, a.rem["id"], a.rem["md5"], path.stat(), a.rem)
            return "skipped", None
        self._fetch(a.rem, path, hooks, stats)
        self._record(a.rel, a.rem["id"], a.rem["md5"] or md5_of(path), path.stat(), a.rem)
        return "downloaded", None

    def _do_both(self, a: Action, hooks, stats):
        path = self.local_root / a.rel
        md5, rec = md5_of(path), self.state.get(a.rel)
        if a.rem["md5"] and md5 == a.rem["md5"]:             # same content on both sides
            self._record(a.rel, a.rem["id"], md5, path.stat(), a.rem)
            return "skipped", None
        if rec and md5 == rec["md5"]:                        # only Drive really changed
            return self._do_pull(a, hooks, stats)
        if rec and rkey(a.rem) == rec.get("rmd5", rec["md5"]):  # only local really changed
            return self._do_push(a, hooks, stats)
        # real conflict: keep the local version as a copy, take Drive's version
        stamp = datetime.now().strftime("%Y-%m-%d %H%M")
        copy, n = path.with_name(f"{path.stem} (conflict {stamp}){path.suffix}"), 2
        while copy.exists():
            copy, n = path.with_name(f"{path.stem} (conflict {stamp} {n}){path.suffix}"), n + 1
        os.replace(path, copy)
        self._fetch(a.rem, path, hooks, stats)
        self._record(a.rel, a.rem["id"], a.rem["md5"] or md5_of(path), path.stat(), a.rem)
        return "conflicts", f"{a.rel} (your version kept as {copy.name})"

    def _do_del_remote(self, a: Action, hooks, stats):
        rec = self.state.get(a.rel) or {}
        fid = rec.get("id") or (self.remote or {}).get(a.rel, {}).get("id")
        if fid:
            try:
                self.svc.files().update(fileId=fid, body={"trashed": True},
                                        supportsAllDrives=True).execute()
                self.touched[fid] = "TRASHED"
            except HttpError as e:
                if e.resp.status != 404:
                    raise
        self._forget(a.rel)
        return "deleted", f"{a.rel} (moved to Drive trash)"

    def _do_del_local(self, a: Action, hooks, stats):
        path = self.local_root / a.rel
        if path.exists():
            try:
                from send2trash import send2trash
                send2trash(str(path))
            except ImportError:
                path.unlink()
        self._forget(a.rel)
        return "deleted", f"{a.rel} (moved to Recycle Bin)"

    def _do_forget(self, a: Action, hooks, stats):
        self._forget(a.rel)
        return None, None

    def run_once(self, hooks: Optional[Hooks] = None) -> dict:
        return self.execute(self.plan(), hooks)


# ---------- CLI ----------
class _PrintHooks(Hooks):
    def event(self, kind, text):
        log.info("%-10s %s", kind, text)


def main():
    p = argparse.ArgumentParser(description="Sync a local folder with a Google Drive folder")
    p.add_argument("--local", required=True, help="Local folder path")
    p.add_argument("--drive-folder", required=True,
                   help="Drive folder ID (from its URL: drive.google.com/drive/folders/<ID>)")
    p.add_argument("--two-way", action="store_true", help="Also copy Drive changes to the computer")
    p.add_argument("--delete", action="store_true", help="Sync deletions (to Trash / Recycle Bin)")
    p.add_argument("--interval", type=int, default=0, help="Repeat every N seconds (0 = run once)")
    p.add_argument("--exclude", action="append", default=[], help="Extra exclude pattern")
    p.add_argument("--upload-kbps", type=float, default=0, help="Upload speed limit (KB/s)")
    p.add_argument("--download-kbps", type=float, default=0, help="Download speed limit (KB/s)")
    p.add_argument("--credentials", default=str(BASE_DIR / "credentials.json"))
    p.add_argument("--token", default=str(BASE_DIR / "token.json"))
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    local_root = Path(args.local).expanduser().resolve()
    if not local_root.is_dir():
        raise SystemExit(f"Local folder not found: {local_root}")

    svc = get_service(Path(args.credentials), Path(args.token))
    opts = SyncOptions(mode="two_way" if args.two_way else "upload", delete=args.delete,
                       excludes=DEFAULT_EXCLUDES + args.exclude,
                       up=Throttle(args.upload_kbps), down=Throttle(args.download_kbps))
    state_file = BASE_DIR / f".sync_state_{args.drive_folder}.json"
    syncer = DriveSync(svc, local_root, args.drive_folder, state_file, opts)
    while True:
        try:
            stats = syncer.run_once(_PrintHooks())
            log.info("done: up %d, upd %d, down %d, del %d, conflicts %d, errors %d",
                     stats["uploaded"], stats["updated"], stats["downloaded"],
                     stats["deleted"], stats["conflicts"], stats["errors"])
        except Exception as e:  # keep the loop alive
            log.exception("sync failed: %s", e)
        if args.interval <= 0:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
