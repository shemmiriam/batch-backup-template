# Batch Backup & Restore Utility

A template for backing up each batch's `BatchData` folder (rename it in `DATA_DIR_NAMES` in `batchbackup/core.py` to match your layout) to a verified ZIP archive, records everything in SQLite, only deletes the
source after the archive is proven good at the destination, and restores a whole batch or selected images.

## Run

Requires Python 3.9+ (developed on 3.14). **No third-party dependencies.** `Pillow` is optional (enables full image decoding).

```
python run.py --source "<parent folder containing the batches>" --dest "<backup destination>"
# open http://127.0.0.1:8765
```

| Flag | Meaning |
|---|---|
| `--allow-delete` | Without it the app is in **dry-run mode: the source is never deleted**, whatever the UI says. With it, the UI checkbox "Delete source after verified backup" becomes available (still opt-in per run). |
| `--work` | Temp area for archives under construction (default `./work`). |
| `--db` | SQLite file (default `./batchbackup.db`, schema in `schema.sql`, created automatically). |
| `--level` | Deflate level 1-9 (default 6). |

Tests: `python -m unittest discover -s tests -v` (21 tests). They create temporary generated folders, run the utility on them
and delete them; they never touch your real data.

## Compression format: ZIP (Deflate, level 6)

* Example benchmark on one batch of images (243 files, 62.4 MB, read-only):

  | Method | Saved | Time |
  |---|---|---|
  | Deflate L1 | 8.0% | 1.5 s |
  | **Deflate L6 (used)** | **19.3%** | **3.0 s** |
  | Deflate L9 | 22.3% | 4.2 s |
  | xz/LZMA 6 | 23.9% | 22.2 s |
  | bzip2 9 | 30.5% | 7.7 s |

  Level 6 is the knee of the Deflate curve: L9 buys 3 more points for ~40% more time, and xz is 7x slower for under 5 more points.
  bzip2 saved the most here and is also valid inside a ZIP (`ZIP_BZIP2`, one-line change), at the cost of ~2.6x the time and
  of Windows Explorer not opening such archives natively. Deflate was chosen for speed and universal compatibility; see the trade-off in the runbook.
* ZIP has a central directory, so **selected images restore without reading the whole archive**, which tar.gz cannot do.
* Per-entry CRC-32 and a built-in test (`testzip`), universally openable (Explorer, 7-Zip), and stdlib-only: nothing to install on the workstation.
* Folder structure, file names (UTF-8), mtimes and empty directories are preserved. Zip64 handles >4 GB.
* Naming: `<batch>__BatchData__<YYYYMMDD-HHMMSS>.zip` (batches with duplicate names get `name~<path-hash>`).

## Pipeline and safeguards

```
discover -> inventory (path,size,SHA-256 of every source file) -> compress into work dir
 -> verify work archive -> copy to destination as .part -> rename (never overwrite)
 -> confirm destination copy -> record "completed" in DB -> [opt-in] delete source
```

1. The source is **read-only** until the last step. Source files are hashed while being compressed and compared with the
   inventory, so a file changing mid-backup fails the run.
2. **Archive verification:** `testzip` (CRC of all members); archive file list == source list (paths, count, empty dirs,
   no duplicates/extras); **SHA-256 of every archived member == source SHA-256** and size; image sanity check.
3. **Destination confirmation:** destination file size + SHA-256 equal the verified work archive, and it passes `testzip` again.
4. **Name collisions:** timestamped names, `.part` + rename, existing file => new `__dupN` name. Nothing is overwritten.
5. **Deletion guard (only with `--allow-delete` + checkbox):** path must be a `BatchData` folder strictly inside the source root,
   the folder is re-scanned and must be identical (paths, sizes, mtimes) to the inventory, and deletion happens only after
   `completed` is written to the database. Any failure => source kept, reason logged.
6. **Any failure** (unreadable file, destination offline/read-only/full, verification mismatch, empty folder, symlinks)
   keeps the source untouched, deletes only files this run created, and records `failed` + the message.
7. The server only acts on batch ids it discovered under `--source`; the API never accepts arbitrary paths to back up or delete.

### Image validation, and its limits
Always: JPEG SOI/EOI markers, PNG signature + IEND, TIFF/BMP/GIF headers, zero-byte detection (catches truncation).
With Pillow installed: a full decode (`Image.load()`, files <= 64 MB). Limits: without Pillow this is structural, not a decode;
very large TIFFs skip full decode; a flagged image is **reported but doesn't block** the backup, because the archive is
byte-identical to the source (hash-verified) and the problem pre-exists in the source. Flags show in the UI/History.

### Restore
* Full: archive `testzip` + hash against the recorded archive SHA-256 before anything is written; every file is
  re-hashed against the source hash stored in `backup_files`.
* Selected: browse/filter archive contents in the UI, tick files; each file is CRC-checked and SHA-256-checked against the DB.
* Output goes to `<chosen folder>/BatchData/<original relative path>`. Conflict policy: **new folder** (default,
  `BatchData_restored_<timestamp>`), **skip** existing, or **abort**. Never silently overwrites; paths with `..`/absolute are rejected.
* Missing/failed files are listed individually and stored in the `restores` table.

## Database (`schema.sql`)
`backups` (batch, source path, archive path, destination, sizes, file count, ratio, % saved, start/end, duration, status,
verification result + JSON detail, SHA-256 algorithm/archive hash, images checked/flagged, delete requested/done, error),
`backup_events` (step-by-step audit trail), `backup_files` (per-file path/size/SHA-256), `restores` (batch, full/selected,
selected files, destination, policy, counts, outcome, error detail).

## Behaviour on failures
* **Corrupt archive:** verification fails at backup time => nothing placed, source kept. At restore time => refused before writing anything.
* **Destination unavailable / read-only / full:** pre-flight check fails (and is re-checked before copying); source kept.
* **Unreadable source file:** inventory fails with the file named; source kept.

## Known limitations / next steps
* One backup runs at a time; restores run in the request (no progress bar). Add a restore job + progress.
* Windows long paths (>260 chars) are not specially handled; symlinks/junctions are rejected rather than followed.
* The restore destination is typed, not chosen with a native picker (browsers can't return paths).
* Full image decode needs Pillow; no decode of vendor-specific formats. No encryption, no remote/object-storage destination, no retention policy.
* Source cleanup is not transactional against a process kill between "completed" and the delete (the safe direction: source stays).
* No authentication: binds to 127.0.0.1 only.

## License
MIT, see `LICENSE`.
