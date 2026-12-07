#!/usr/bin/env python3
"""
Sync a local folder to a Google Drive folder (one-way: local -> Drive).

- Uploads new files and folders (keeps the same structure).
- Never duplicates: a file that already exists on Drive is matched by name/path.
- Modified files are updated IN PLACE (same Drive file id, old content replaced).
- Optional --delete: files removed locally are moved to Drive trash.
- Runs once, or every N seconds with --interval.

Usage:
    uv run drive_sync.py --local "C:/MyFolder" --drive-folder <FOLDER_ID>
    uv run drive_sync.py --local ./data --drive-folder <FOLDER_ID> --interval 60 --delete
"""
import argparse
import hashlib
import json
import logging
import os
import time
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

SCOPES = ["https://www.googleapis.com/auth/drive"]
FOLDER_MIME = "application/vnd.google-apps.folder"
BASE_DIR = Path(__file__).resolve().parent
IGNORE = {".DS_Store", "Thumbs.db", "desktop.ini"}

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


class DriveSync:
    def __init__(self, service, local_root: Path, drive_root: str,
                 state_file: Path, delete: bool):
        self.svc = service
        self.local_root = local_root
        self.drive_root = drive_root
        self.state_file = state_file
        self.delete = delete
        # state: rel_path -> {"id", "md5", "mtime", "size"}
        self.state = self._load_state()
        self.folder_ids = {"": drive_root}  # rel dir -> drive folder id

    # ----- state -----
    def _load_state(self) -> dict:
        if self.state_file.exists():
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            if data.get("drive_root") == self.drive_root and \
               data.get("local_root") == str(self.local_root):
                return data.get("files", {})
        return {}

    def _save_state(self):
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "drive_root": self.drive_root,
            "local_root": str(self.local_root),
            "files": self.state,
        }, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.state_file)

    # ----- drive lookups -----
    def _find(self, name: str, parent: str, folder: bool):
        mime = f"mimeType = '{FOLDER_MIME}'" if folder else f"mimeType != '{FOLDER_MIME}'"
        q = f"name = '{q_escape(name)}' and '{parent}' in parents and {mime} and trashed = false"
        res = self.svc.files().list(
            q=q, fields="files(id, md5Checksum)", pageSize=10,
            supportsAllDrives=True, includeItemsFromAllDrives=True).execute()
        files = res.get("files", [])
        return files[0] if files else None

    def _folder_id(self, rel_dir: str) -> str:
        """Return Drive folder id for a relative dir, creating it if needed."""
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
            log.info("📁 created folder: %s", rel_dir)
        self.folder_ids[rel_dir] = fid
        return fid

    # ----- file ops -----
    def _upload_new(self, rel: str, path: Path, parent_id: str) -> str:
        media = MediaFileUpload(str(path), resumable=True)
        f = self.svc.files().create(
            body={"name": path.name, "parents": [parent_id]},
            media_body=media, fields="id", supportsAllDrives=True).execute()
        log.info("⬆️  uploaded: %s", rel)
        return f["id"]

    def _update(self, rel: str, path: Path, file_id: str):
        media = MediaFileUpload(str(path), resumable=True)
        self.svc.files().update(
            fileId=file_id, media_body=media, supportsAllDrives=True).execute()
        log.info("🔄 updated: %s", rel)

    def _sync_file(self, rel: str, path: Path):
        st = path.stat()
        rec = self.state.get(rel)
        # Fast path: unchanged since last sync
        if rec and rec["mtime"] == st.st_mtime and rec["size"] == st.st_size:
            return "skipped"
        local_md5 = md5_of(path)
        if rec and rec["md5"] == local_md5:
            rec.update(mtime=st.st_mtime, size=st.st_size)
            return "skipped"

        parent_rel = rel.rpartition("/")[0]
        parent_id = self._folder_id(parent_rel)

        file_id = rec["id"] if rec else None
        if not file_id:
            # Not in state: check Drive to avoid duplicates
            existing = self._find(path.name, parent_id, folder=False)
            if existing:
                file_id = existing["id"]
                if existing.get("md5Checksum") == local_md5:
                    log.info("✔️  already on drive: %s", rel)
                    self.state[rel] = dict(id=file_id, md5=local_md5,
                                           mtime=st.st_mtime, size=st.st_size)
                    return "skipped"

        action = "updated" if file_id else "uploaded"
        try:
            if file_id:
                self._update(rel, path, file_id)
            else:
                file_id = self._upload_new(rel, path, parent_id)
        except HttpError as e:
            if file_id and e.resp.status == 404:  # removed on Drive -> re-upload
                file_id = self._upload_new(rel, path, parent_id)
                action = "uploaded"
            else:
                raise
        self.state[rel] = dict(id=file_id, md5=local_md5,
                               mtime=st.st_mtime, size=st.st_size)
        return action

    def _handle_deleted(self, seen: set):
        for rel in list(self.state):
            if rel in seen:
                continue
            if self.delete:
                try:
                    self.svc.files().update(fileId=self.state[rel]["id"],
                                            body={"trashed": True},
                                            supportsAllDrives=True).execute()
                    log.info("🗑️  trashed on drive: %s", rel)
                except HttpError as e:
                    if e.resp.status != 404:
                        raise
            del self.state[rel]

    # ----- main -----
    def scan(self):
        """Walk the local folder. Return (pending, seen):
        pending = files that are new/changed since last sync (cheap: mtime+size)."""
        pending, seen = [], set()
        for dirpath, dirnames, filenames in os.walk(self.local_root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for fn in filenames:
                if fn in IGNORE or fn.startswith("~$") or fn.startswith("."):
                    continue
                path = Path(dirpath) / fn
                rel = path.relative_to(self.local_root).as_posix()
                seen.add(rel)
                rec = self.state.get(rel)
                try:
                    st = path.stat()
                except OSError:
                    continue
                if rec and rec["mtime"] == st.st_mtime and rec["size"] == st.st_size:
                    continue
                pending.append((rel, path))
        return pending, seen

    def run_once(self, on_progress=None, should_stop=None, wait_if_paused=None,
                 scan_result=None):
        """One sync pass. Hooks (all optional):
        on_progress(stats)  -> called after each file
        should_stop()       -> return True to abort the pass
        wait_if_paused()    -> blocks while paused
        scan_result         -> (pending, seen) from an earlier scan(), to skip re-scanning
        """
        pending, seen = scan_result or self.scan()
        stats = {"total": len(pending), "done": 0, "uploaded": 0,
                 "updated": 0, "skipped": 0, "errors": 0, "current": ""}
        if on_progress:
            on_progress(stats)
        for rel, path in pending:
            if wait_if_paused:
                wait_if_paused()
            if should_stop and should_stop():
                break
            stats["current"] = rel
            try:
                action = self._sync_file(rel, path)
                stats[action] += 1
            except (OSError, HttpError) as e:
                stats["errors"] += 1
                log.error("❌ %s: %s", rel, e)
            stats["done"] += 1
            self._save_state()
            if on_progress:
                on_progress(stats)
        else:
            self._handle_deleted(seen)
        stats["current"] = ""
        self._save_state()
        return stats

def main():
    p = argparse.ArgumentParser(description="Sync local folder -> Google Drive folder")
    p.add_argument("--local", required=True, help="Local folder path")
    p.add_argument("--drive-folder", required=True,
                   help="Drive folder ID (from its URL: drive.google.com/drive/folders/<ID>)")
    p.add_argument("--interval", type=int, default=0,
                   help="Repeat every N seconds (0 = run once)")
    p.add_argument("--delete", action="store_true",
                   help="Trash files on Drive when they are deleted locally")
    p.add_argument("--credentials", default=str(BASE_DIR / "credentials.json"))
    p.add_argument("--token", default=str(BASE_DIR / "token.json"))
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(message)s", datefmt="%H:%M:%S")

    local_root = Path(args.local).expanduser().resolve()
    if not local_root.is_dir():
        raise SystemExit(f"Local folder not found: {local_root}")

    svc = get_service(Path(args.credentials), Path(args.token))
    state_file = BASE_DIR / f".sync_state_{args.drive_folder}.json"
    syncer = DriveSync(svc, local_root, args.drive_folder, state_file, args.delete)

    while True:
        log.info("🔁 sync started")
        try:
            syncer.run_once()
            log.info("✅ sync done")
        except Exception as e:  # keep the loop alive
            log.exception("sync failed: %s", e)
        if args.interval <= 0:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
