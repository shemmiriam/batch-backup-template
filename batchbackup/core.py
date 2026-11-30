"""Backup / verify / restore engine.

Pipeline (the source is only ever READ until the very last step):
  inventory -> compress (work dir) -> verify archive -> copy to destination
  -> verify destination copy -> record 'completed' -> (optional) delete source
"""
import hashlib
import io
import json
import os
import re
import shutil
import time
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath

from .db import Database

CHUNK = 1 << 20
DATA_DIR_NAMES = ("batchdata",)
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".gif"}
PILLOW_MAX_BYTES = 64 * 1024 * 1024   # only fully decode images up to this size

try:  # optional: deeper image validation when Pillow is installed
    from PIL import Image
except Exception:  # pragma: no cover
    Image = None


class BackupError(Exception):
    """An expected, operator-presentable failure."""

    def __init__(self, message, stage="error"):
        super().__init__(message)
        self.stage = stage


def noop(*_a, **_k):
    pass


def human(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


# --------------------------------------------------------------------------
# Inventory
# --------------------------------------------------------------------------
@dataclass
class FileMeta:
    size: int
    sha256: str = ""
    mtime_ns: int = 0


@dataclass
class Inventory:
    files: dict = field(default_factory=dict)   # rel posix path -> FileMeta
    dirs: set = field(default_factory=set)      # rel posix dir paths
    total_size: int = 0


def walk_tree(root: Path):
    """Yield (rel_posix, is_dir, size, mtime_ns). Raises BackupError on unreadable/unsafe entries."""
    problems = []
    out = []

    # os.scandir returns type/size/mtime with the directory listing, so there is no
    # extra round-trip per file (matters a lot on network shares).
    def scan(d: str, rel: str):
        try:
            with os.scandir(d) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as e:
            problems.append(f"{d}: {e.strerror or e}")
            return
        for e in entries:
            r = f"{rel}/{e.name}" if rel else e.name
            try:
                if e.is_symlink() or getattr(e, "is_junction", lambda: False)():
                    problems.append(f"{e.path}: symbolic link/junction not supported")
                elif e.is_dir(follow_symlinks=False):
                    out.append((r, True, 0, 0))
                    scan(e.path, r)
                else:
                    st = e.stat(follow_symlinks=False)
                    out.append((r, False, st.st_size, st.st_mtime_ns))
            except OSError as ex:
                problems.append(f"{e.path}: {ex.strerror or ex}")

    scan(str(root), "")
    if problems:
        raise BackupError(f"{len(problems)} inaccessible item(s); first: {problems[0]}", "inventory")
    return out


def quick_stats(bdir: Path):
    """Cheap scan for the discovery screen: (file_count, total_size, warning)."""
    try:
        entries = walk_tree(bdir)
    except BackupError as e:
        return 0, 0, str(e)
    files = [e for e in entries if not e[1]]
    return len(files), sum(e[2] for e in files), ""


def build_inventory(bdir: Path, progress=noop) -> Inventory:
    inv = Inventory()
    entries = walk_tree(bdir)
    total = sum(e[2] for e in entries if not e[1])
    done = 0
    for rel, is_dir, size, mtime in entries:
        if is_dir:
            inv.dirs.add(rel)
            continue
        h = hashlib.sha256()
        try:
            with open(bdir / rel, "rb") as fh:
                while chunk := fh.read(CHUNK):
                    h.update(chunk)
                    done += len(chunk)
                    progress("inventory", done, total, rel)
        except OSError as e:
            raise BackupError(f"Cannot read {rel}: {e.strerror or e}", "inventory")
        inv.files[rel] = FileMeta(size, h.hexdigest(), mtime)
        inv.total_size += size
    return inv


# --------------------------------------------------------------------------
# Compression
# --------------------------------------------------------------------------
def compress(bdir: Path, inv: Inventory, zip_path: Path, level: int, progress=noop):
    total, done = inv.total_size, 0
    with zipfile.ZipFile(zip_path, "x", zipfile.ZIP_DEFLATED, allowZip64=True,
                         compresslevel=level, strict_timestamps=False) as zf:
        for d in sorted(inv.dirs):
            zf.mkdir(d)
        for rel, meta in inv.files.items():
            zi = zipfile.ZipInfo.from_file(bdir / rel, rel, strict_timestamps=False)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi._compresslevel = level  # honoured by ZipFile.open(..., 'w')
            h = hashlib.sha256()
            try:
                with open(bdir / rel, "rb") as src, zf.open(zi, "w", force_zip64=meta.size > (1 << 30)) as out:
                    while chunk := src.read(CHUNK):
                        h.update(chunk)
                        out.write(chunk)
                        done += len(chunk)
                        progress("compressing", done, total, rel)
            except OSError as e:
                raise BackupError(f"Cannot read {rel} during compression: {e.strerror or e}", "compress")
            if h.hexdigest() != meta.sha256:
                raise BackupError(f"{rel} changed while the backup was running", "compress")


# --------------------------------------------------------------------------
# Verification
# --------------------------------------------------------------------------
PNG_SIG = b"\x89PNG\r\n\x1a\n"
PNG_END = b"\x00\x00\x00\x00IEND\xaeB`\x82"


def check_image(name, size, head, tail, data):
    """Return '' if plausible, else a reason. Structural checks always; full decode if Pillow + data."""
    ext = PurePosixPath(name).suffix.lower()
    if size == 0:
        return "empty file"
    if ext in (".jpg", ".jpeg"):
        if head[:2] != b"\xff\xd8":
            return "missing JPEG SOI marker"
        if tail.rstrip(b"\x00")[-2:] != b"\xff\xd9":
            return "missing JPEG EOI marker (truncated?)"
    elif ext == ".png":
        if head[:8] != PNG_SIG:
            return "bad PNG signature"
        if tail[-12:] != PNG_END:
            return "missing PNG IEND chunk (truncated?)"
    elif ext in (".tif", ".tiff"):
        if head[:4] not in (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+"):
            return "bad TIFF header"
    elif ext == ".bmp":
        if head[:2] != b"BM":
            return "bad BMP header"
    elif ext == ".gif":
        if head[:4] != b"GIF8":
            return "bad GIF header"
    if Image is not None and data is not None:
        try:
            with Image.open(io.BytesIO(data)) as im:
                im.load()
        except Exception as e:
            return f"decode failed: {type(e).__name__}: {e}"
    return ""


@dataclass
class VerifyReport:
    ok: bool = False
    zip_test: bool = False
    file_list_match: bool = False
    hashes_match: bool = False
    file_count: int = 0
    images_checked: int = 0
    image_failures: list = field(default_factory=list)
    image_mode: str = "structural"
    errors: list = field(default_factory=list)

    def to_json(self):
        return json.dumps(self.__dict__)


def verify_archive(zip_path: Path, inv: Inventory, progress=noop, stage="verifying") -> VerifyReport:
    """Archive structure + file list + SHA-256 of every member vs the source inventory + image sanity."""
    rep = VerifyReport(image_mode="full decode (Pillow)" if Image else "structural (header/footer markers)")
    try:
        zf = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError) as e:
        rep.errors.append(f"Archive cannot be opened: {e}")
        return rep
    with zf:
        # 1. structural integrity (CRC of every member)
        try:
            bad = zf.testzip()
        except Exception as e:
            bad = f"{type(e).__name__}: {e}"
        if bad:
            rep.errors.append(f"Archive integrity test failed at: {bad}")
            return rep
        rep.zip_test = True

        # 2. file list: relative paths + counts
        infos = zf.infolist()
        file_infos = [i for i in infos if not i.is_dir()]
        dir_names = {i.filename.rstrip("/") for i in infos if i.is_dir()}
        names = [i.filename for i in file_infos]
        dupes = [n for n, c in Counter(names).items() if c > 1]
        missing = sorted(set(inv.files) - set(names))
        extra = sorted(set(names) - set(inv.files))
        rep.file_count = len(names)
        if dupes:
            rep.errors.append(f"Duplicate entries in archive: {dupes[:3]}")
        if missing:
            rep.errors.append(f"{len(missing)} file(s) missing from archive, e.g. {missing[0]}")
        if extra:
            rep.errors.append(f"{len(extra)} unexpected file(s) in archive, e.g. {extra[0]}")
        if dir_names != inv.dirs:
            rep.errors.append("Directory structure differs from source")
        if len(names) != len(inv.files):
            rep.errors.append(f"File count mismatch: archive {len(names)} vs source {len(inv.files)}")
        if rep.errors:
            return rep
        rep.file_list_match = True

        # 3. content: stream each member, compare SHA-256 + size; sniff images in the same pass
        total, done = inv.total_size, 0
        for info in file_infos:
            meta = inv.files[info.filename]
            is_img = PurePosixPath(info.filename).suffix.lower() in IMAGE_EXT
            keep = Image is not None and is_img and meta.size <= PILLOW_MAX_BYTES
            buf = bytearray() if keep else None
            head, tail, size = b"", b"", 0
            h = hashlib.sha256()
            try:
                with zf.open(info) as fh:
                    while chunk := fh.read(CHUNK):
                        h.update(chunk)
                        size += len(chunk)
                        if not head:
                            head = chunk[:32]
                        tail = (tail + chunk)[-64:]
                        if buf is not None:
                            buf += chunk
                        done += len(chunk)
                        progress(stage, done, total, info.filename)
            except Exception as e:
                rep.errors.append(f"Cannot read {info.filename} from archive: {e}")
                return rep
            if size != meta.size or h.hexdigest() != meta.sha256:
                rep.errors.append(f"Content mismatch (SHA-256/size): {info.filename}")
                return rep
            if is_img:
                rep.images_checked += 1
                why = check_image(info.filename, size, head, tail, bytes(buf) if buf is not None else None)
                if why:
                    rep.image_failures.append({"file": info.filename, "reason": why})
        rep.hashes_match = True
    rep.ok = True
    return rep


def sha256_file(path: Path, progress=noop, stage="hashing"):
    h = hashlib.sha256()
    total = os.path.getsize(path)
    done = 0
    with open(path, "rb") as fh:
        while chunk := fh.read(CHUNK):
            h.update(chunk)
            done += len(chunk)
            progress(stage, done, total, path.name)
    return h.hexdigest()


# --------------------------------------------------------------------------
# Service
# --------------------------------------------------------------------------
def sanitize(name):
    return re.sub(r"[^\w.\-]+", "_", name).strip("_") or "batch"


class Service:
    def __init__(self, db: Database, source_root, dest_root, work_dir, allow_delete=False, level=6):
        self.db = db
        self.source_root = Path(source_root).resolve()
        self.dest_root = Path(dest_root)
        self.work_dir = Path(work_dir)
        self.allow_delete = allow_delete
        self.level = level
        self.work_dir.mkdir(parents=True, exist_ok=True)

    # ---- discovery -------------------------------------------------------
    def discover(self, max_depth=2):
        root = self.source_root
        if not root.is_dir():
            raise BackupError(f"Source folder not found or not a folder: {root}", "discover")
        found, warnings = [], []

        def scan(d: Path, depth):
            try:
                children = sorted((e for e in os.scandir(d) if e.is_dir(follow_symlinks=False)),
                                  key=lambda e: e.name.lower())
            except OSError as e:
                warnings.append(f"{d}: {e.strerror or e}")
                return
            bdir = next((c for c in children if c.name.lower() in DATA_DIR_NAMES), None)
            if bdir is not None:
                found.append((d, Path(bdir.path)))
                return
            if depth < max_depth:
                for c in children:
                    scan(Path(c.path), depth + 1)

        for c in sorted(os.scandir(root), key=lambda e: e.name.lower()):
            try:
                if c.is_dir(follow_symlinks=False):
                    scan(Path(c.path), 1)
            except OSError as e:
                warnings.append(f"{c.path}: {e.strerror or e}")

        names = Counter(d.name.lower() for d, _ in found)
        latest = self.db.latest_by_source()
        batches = []
        for d, bdir in found:
            bid = sanitize(d.name)
            if names[d.name.lower()] > 1:   # duplicate batch names -> disambiguate by path hash
                bid += "~" + hashlib.sha1(str(bdir).encode()).hexdigest()[:6]
            files, size, warn = quick_stats(bdir)
            rec = latest.get(str(bdir))
            status = "pending"
            if rec:
                status = {"completed": "already_backed_up", "failed": "failed"}.get(rec["status"], "in_progress")
            if warn:
                status = "failed" if status == "pending" else status
            batches.append({
                "id": bid, "name": d.name, "path": str(bdir), "files": files, "size": size,
                "empty": files == 0, "warning": warn, "status": status,
                "last": self._summary(rec) if rec else None,
            })
        # batches whose source folder is gone but have a completed backup
        present = {b["path"] for b in batches}
        for path, rec in latest.items():
            if path not in present and rec["status"] == "completed" and rec["source_deleted"]:
                batches.append({"id": rec["batch_id"], "name": rec["batch_name"], "path": path, "files": rec["file_count"],
                                "size": rec["original_size"], "empty": False, "warning": "", "status": "backed_up",
                                "last": self._summary(rec), "source_removed": True})
        return {"batches": batches, "warnings": warnings}

    @staticmethod
    def _summary(r):
        return {k: r[k] for k in ("id", "status", "original_size", "compressed_size", "saved_percent",
                                  "compression_ratio", "verification_result", "source_deleted", "error",
                                  "images_failed", "archive_path", "ended_at")}

    # ---- backup ----------------------------------------------------------
    def preflight_destination(self):
        d = self.dest_root
        if not d.exists():
            raise BackupError(f"Backup destination is unavailable: {d}", "preflight")
        if not d.is_dir():
            raise BackupError(f"Backup destination is not a folder: {d}", "preflight")
        probe = d / f".write_test_{os.getpid()}"
        try:
            probe.write_bytes(b"ok")
            probe.unlink()
        except OSError as e:
            raise BackupError(f"Backup destination is not writable ({e.strerror or e})", "preflight")

    def run_backup(self, batch, delete_source=False, force=False, progress=noop):
        bdir = Path(batch["path"])
        if self.source_root not in bdir.resolve().parents:
            raise BackupError("Refusing to operate outside the configured source folder", "safety")
        prior = self.db.latest_by_source().get(str(bdir))
        if prior and prior["status"] == "completed" and not force:
            return {"status": "skipped", "message": "Already backed up (use 'force' to back up again)"}
        delete_source = bool(delete_source and self.allow_delete)

        t0 = time.monotonic()
        bid = self.db.create_backup(batch_id=batch["id"], batch_name=batch["name"], source_path=str(bdir),
                                    destination=str(self.dest_root), status="started", compression_level=self.level,
                                    verification_result="pending", delete_requested=int(bool(delete_source)))
        event = lambda stage, msg="": self.db.add_event(bid, stage, msg)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        archive_name = f"{batch['id']}__BatchData__{stamp}.zip"
        work_zip = self.work_dir / (archive_name + ".part")
        placed = None
        step = {"stage": "started"}

        def prog(stage, done, total, msg=""):
            step["stage"] = stage
            progress(bid, stage, done, total, msg)

        try:
            event("started", f"source={bdir} delete_source={delete_source}")
            self.preflight_destination()

            prog("inventory", 0, 1)
            inv = build_inventory(bdir, prog)
            if not inv.files:
                raise BackupError("BatchData folder is empty - nothing to back up", "inventory")
            self.db.update_backup(bid, original_size=inv.total_size, file_count=len(inv.files), status="compressing")
            self.db.add_files(bid, [(r, m.size, m.sha256) for r, m in inv.files.items()])
            event("inventory", f"{len(inv.files)} files, {human(inv.total_size)}, sha256 recorded")

            if shutil.disk_usage(self.work_dir).free < inv.total_size * 1.05:
                raise BackupError("Not enough free space in the work area", "compress")
            compress(bdir, inv, work_zip, self.level, prog)
            csize = work_zip.stat().st_size
            event("compressed", f"{human(csize)} at deflate level {self.level}")

            self.db.update_backup(bid, status="verifying")
            rep = verify_archive(work_zip, inv, prog)
            if not rep.ok:
                self.db.update_backup(bid, verification_result="failed", verification_detail=rep.to_json(),
                                      compressed_size=csize)
                raise BackupError("Archive verification failed: " + "; ".join(rep.errors), "verify")
            self.db.update_backup(bid, status="verified", verification_detail=rep.to_json(),
                                  images_checked=rep.images_checked, images_failed=len(rep.image_failures))
            event("verified", f"zip test OK, file list OK, {rep.file_count} SHA-256 OK, "
                              f"{rep.images_checked} images checked ({len(rep.image_failures)} flagged)")

            # ---- place at destination, never overwriting ----
            self.db.update_backup(bid, status="copying")
            self.preflight_destination()
            if shutil.disk_usage(self.dest_root).free < csize * 1.02:
                raise BackupError("Not enough free space at the backup destination", "copy")
            work_hash = sha256_file(work_zip)
            placed = self._place(work_zip, archive_name, prog)
            event("copied", f"{placed}")
            if placed.stat().st_size != csize or sha256_file(placed, prog, "confirming") != work_hash:
                raise BackupError("Destination copy does not match the verified archive", "confirm")
            try:
                with zipfile.ZipFile(placed) as z:
                    if z.testzip() is not None:
                        raise BackupError("Destination archive failed integrity test", "confirm")
            except (zipfile.BadZipFile, OSError) as e:
                raise BackupError(f"Destination archive is not readable: {e}", "confirm")
            event("confirmed", "destination copy hash + zip test OK")

            ratio = inv.total_size / csize if csize else 0
            saved = (1 - csize / inv.total_size) * 100 if inv.total_size else 0
            self.db.update_backup(bid, status="completed", verification_result="passed",
                                  archive_name=placed.name, archive_path=str(placed), archive_sha256=work_hash,
                                  compressed_size=csize, compression_ratio=round(ratio, 4),
                                  saved_percent=round(saved, 2),
                                  ended_at=self._now(), duration_seconds=round(time.monotonic() - t0, 2))
            placed = None   # success is recorded: the destination archive is now the backup and must never be removed
            try:
                work_zip.unlink(missing_ok=True)
            except OSError:
                pass

            # ---- cleanup (only after the success is recorded) ----
            deleted = False
            if delete_source:
                try:
                    self._delete_source(bdir, inv)
                    deleted = True
                    self.db.update_backup(bid, source_deleted=1,
                                          duration_seconds=round(time.monotonic() - t0, 2), ended_at=self._now())
                    event("source_deleted", str(bdir))
                except BackupError as e:      # the backup is still good; keep the source
                    event("source_kept", str(e))
                    self.db.update_backup(bid, error=f"Source kept: {e}")
                except Exception as e:        # e.g. DB hiccup after deletion: never touch the archive
                    deleted = not bdir.exists()
                    print(f"post-backup cleanup error for backup {bid}: {type(e).__name__}: {e}")
            else:
                event("source_kept", "dry-run / deletion not requested - source left untouched")
            return {"status": "completed", "backup_id": bid, "source_deleted": deleted,
                    "original_size": inv.total_size, "compressed_size": csize, "saved_percent": round(saved, 2)}
        except Exception as e:
            msg = str(e) if isinstance(e, BackupError) else f"Unexpected {type(e).__name__}: {e}"
            stage = getattr(e, "stage", step["stage"])
            event("failed", f"[{stage}] {msg}")
            # only ever remove files WE created (work archive / our destination copy), never the source
            work_zip.unlink(missing_ok=True)
            if placed is not None:
                placed.unlink(missing_ok=True)
            self.db.update_backup(bid, status="failed", error=msg, ended_at=self._now(),
                                  duration_seconds=round(time.monotonic() - t0, 2),
                                  verification_result=("failed" if stage in ("verify", "confirm") else "pending"))
            return {"status": "failed", "backup_id": bid, "error": msg}

    @staticmethod
    def _now():
        from .db import utcnow
        return utcnow()

    def _place(self, work_zip: Path, archive_name: str, prog) -> Path:
        final = self.dest_root / archive_name
        n = 0
        while final.exists():
            n += 1
            final = self.dest_root / f"{Path(archive_name).stem}__dup{n}.zip"
        part = final.with_name(final.name + ".part")
        try:
            total, done = work_zip.stat().st_size, 0
            with open(work_zip, "rb") as src, open(part, "xb") as out:
                while chunk := src.read(CHUNK):
                    out.write(chunk)
                    done += len(chunk)
                    prog("copying", done, total, final.name)
                out.flush()
                os.fsync(out.fileno())
            if final.exists():          # lost a race: never overwrite
                raise BackupError("Destination name collision", "copy")
            os.rename(part, final)      # fails (rather than overwrites) on Windows if final exists
        except OSError as e:
            part.unlink(missing_ok=True)
            raise BackupError(f"Cannot write to destination: {e.strerror or e}", "copy")
        except BackupError:
            part.unlink(missing_ok=True)
            raise
        return final

    def _delete_source(self, bdir: Path, inv: Inventory):
        real = bdir.resolve()
        if real == self.source_root or real.name.lower() not in DATA_DIR_NAMES or self.source_root not in real.parents:
            raise BackupError("Refusing to delete: path is not a BatchData folder inside the source root", "delete")
        # unchanged since the inventory? (guards against files added/edited while we were backing up)
        try:
            now = {r: (s, m) for r, d, s, m in walk_tree(bdir) if not d}
        except BackupError as e:
            raise BackupError(f"Source re-check failed: {e}", "delete")
        before = {r: (m.size, m.mtime_ns) for r, m in inv.files.items()}
        if now != before:
            raise BackupError("Source changed after backup started; not deleting", "delete")
        try:
            shutil.rmtree(bdir)
        except OSError as e:
            raise BackupError(f"Delete failed: {e.strerror or e}", "delete")
        if bdir.exists():
            raise BackupError("Source folder still present after delete", "delete")

    # ---- restore -----------------------------------------------------------
    def list_archive(self, backup_id, query="", limit=2000):
        rec = self._backup_for_restore(backup_id)
        try:
            with zipfile.ZipFile(rec["archive_path"]) as zf:
                items = [{"path": i.filename, "size": i.file_size, "compressed": i.compress_size}
                         for i in zf.infolist() if not i.is_dir()]
        except (zipfile.BadZipFile, OSError) as e:
            raise BackupError(f"Archive is not readable: {e}", "restore")
        q = query.lower()
        if q:
            items = [i for i in items if q in i["path"].lower()]
        return {"total": len(items), "items": items[:limit]}

    def _backup_for_restore(self, backup_id):
        rec = self.db.get_backup(backup_id)
        if not rec or rec["status"] != "completed":
            raise BackupError("No completed backup with that id", "restore")
        if not rec["archive_path"] or not Path(rec["archive_path"]).is_file():
            raise BackupError(f"Archive file is missing: {rec['archive_path']}", "restore")
        return rec

    def restore(self, backup_id, destination, files=None, conflict="new_folder", progress=noop):
        """files=None -> full restore. conflict: new_folder | skip | abort."""
        mode = "selected" if files else "full"
        destination = str(destination).strip().strip("\"'").strip()   # tolerate pasted spaces/quotes
        rid = self.db.create_restore(
            backup_id=backup_id, mode=mode, destination=str(destination), status="started",
            conflict_policy=conflict, selected_files=json.dumps(files) if files else None,
            batch_name=(self.db.get_backup(backup_id) or {}).get("batch_name"))
        restored, skipped, failed = [], [], []
        target = None
        try:
            if conflict not in ("new_folder", "skip", "abort"):
                raise BackupError("Unknown conflict policy", "restore")
            rec = self._backup_for_restore(backup_id)
            archive = Path(rec["archive_path"])
            dest = Path(destination)
            if not str(destination).strip():
                raise BackupError("Choose a restore destination", "restore")
            try:
                dest.mkdir(parents=True, exist_ok=True)
                probe = dest / f".write_test_{os.getpid()}"
                probe.write_bytes(b"ok")
                probe.unlink()
            except OSError as e:
                raise BackupError(f"Restore destination is not usable: {e.strerror or e}", "restore")

            manifest = self.db.file_hashes(backup_id)
            try:
                zf = zipfile.ZipFile(archive)
            except (zipfile.BadZipFile, OSError) as e:
                raise BackupError(f"Archive is corrupt or unreadable: {e}", "restore")
            with zf:
                members = {i.filename: i for i in zf.infolist()}
                if mode == "full":
                    # whole archive: full integrity test + archive hash against what we recorded
                    if zf.testzip() is not None:
                        raise BackupError("Archive failed its integrity test; restore aborted", "restore")
                    if rec["archive_sha256"] and sha256_file(archive, progress, "checking archive") != rec["archive_sha256"]:
                        raise BackupError("Archive hash differs from the recorded hash; restore aborted", "restore")
                    wanted = [n for n, i in members.items() if not i.is_dir()]
                    empty_dirs = [n for n, i in members.items() if i.is_dir()]
                else:
                    wanted = list(dict.fromkeys(files))
                    empty_dirs = []
                    for w in wanted:
                        if w not in members or members[w].is_dir():
                            failed.append({"file": w, "reason": "not found in archive"})
                    wanted = [w for w in wanted if w in members and not members[w].is_dir()]

                base = dest / "BatchData"
                targets = {w: self._safe_target(base, w) for w in wanted}
                clashes = [w for w, t in targets.items() if t.exists()]
                if mode == "full" and base.exists() and any(base.iterdir()):
                    clashes = clashes or ["(existing folder)"]
                if clashes:
                    if conflict == "abort":
                        raise BackupError(f"{len(clashes)} file(s) already exist at the destination; nothing restored", "restore")
                    if conflict == "new_folder":
                        base = dest / f"BatchData_restored_{datetime.now():%Y%m%d-%H%M%S}"
                        targets = {w: self._safe_target(base, w) for w in wanted}
                target = base
                for d in empty_dirs:
                    self._safe_target(base, d.rstrip("/")).mkdir(parents=True, exist_ok=True)

                total = sum(members[w].file_size for w in wanted)
                done = 0
                for w in wanted:
                    t = targets[w]
                    if t.exists():
                        skipped.append({"file": w, "reason": "already exists"})
                        continue
                    part = t.with_name(t.name + ".restoring")
                    try:
                        t.parent.mkdir(parents=True, exist_ok=True)
                        h = hashlib.sha256()
                        with zf.open(members[w]) as src, open(part, "xb") as out:
                            while chunk := src.read(CHUNK):
                                h.update(chunk)
                                out.write(chunk)
                                done += len(chunk)
                                progress("restoring", done, total, w)
                        want = manifest.get(w)
                        if want and h.hexdigest() != want["sha256"]:
                            raise BackupError("checksum differs from the original", "restore")
                        os.rename(part, t)
                        restored.append(w)
                    except Exception as e:
                        part.unlink(missing_ok=True)
                        failed.append({"file": w, "reason": str(e) if isinstance(e, BackupError) else f"{type(e).__name__}: {e}"})
                if mode == "full":
                    absent = [n for n in manifest if n not in members]
                    failed += [{"file": n, "reason": "missing from archive"} for n in absent]

            status = "completed" if not failed else ("completed_with_errors" if restored else "failed")
            self.db.update_restore(rid, status=status, ended_at=self._now(), target_folder=str(target),
                                   files_restored=len(restored), files_skipped=len(skipped), files_failed=len(failed),
                                   detail=json.dumps({"skipped": skipped[:200], "failed": failed[:200]}))
            return {"status": status, "restore_id": rid, "target_folder": str(target), "restored": len(restored),
                    "skipped": skipped, "failed": failed}
        except Exception as e:
            msg = str(e) if isinstance(e, BackupError) else f"Unexpected {type(e).__name__}: {e}"
            self.db.update_restore(rid, status="failed", ended_at=self._now(), error=msg,
                                   target_folder=str(target) if target else None,
                                   files_restored=len(restored), files_skipped=len(skipped), files_failed=len(failed))
            return {"status": "failed", "restore_id": rid, "error": msg, "restored": len(restored),
                    "skipped": skipped, "failed": failed}

    @staticmethod
    def _safe_target(base: Path, rel: str) -> Path:
        p = PurePosixPath(rel)
        if p.is_absolute() or ".." in p.parts or ":" in rel.split("/")[0]:
            raise BackupError(f"Unsafe path in archive: {rel}", "restore")
        t = base.joinpath(*p.parts)
        if base.resolve() not in t.resolve().parents and t.resolve() != base.resolve():
            raise BackupError(f"Unsafe path in archive: {rel}", "restore")
        return t
