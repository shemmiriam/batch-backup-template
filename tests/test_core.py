import hashlib
import json
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from make_testdata import make  # noqa: E402
from batchbackup import core  # noqa: E402
from batchbackup.db import Database  # noqa: E402


def tree_hashes(root: Path):
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.src, self.dest, self.work = self.tmp / "src", self.tmp / "dest", self.tmp / "work"
        self.src.mkdir(); self.dest.mkdir()
        make(self.src, 2)
        self.svc = core.Service(Database(self.tmp / "t.db"), self.src, self.dest, self.work, allow_delete=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def batch(self, i=0):
        return self.svc.discover()["batches"][i]


class BackupTests(Base):
    def test_discovery_and_status(self):
        bs = self.svc.discover()["batches"]
        self.assertEqual([b["status"] for b in bs], ["pending", "pending"])
        self.assertTrue(all(b["files"] > 0 for b in bs))

    def test_empty_and_duplicate_names(self):
        (self.src / "EMPTY" / "BatchData").mkdir(parents=True)
        (self.src / "X" / "BATCH_001" / "BatchData").mkdir(parents=True)   # duplicate name, nested
        (self.src / "X" / "BATCH_001" / "BatchData" / "a.png").write_bytes(b"x")
        bs = self.svc.discover()["batches"]
        ids = [b["id"] for b in bs]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(any("~" in i for i in ids))
        empty = next(b for b in bs if b["name"] == "EMPTY")
        r = self.svc.run_backup(empty)
        self.assertEqual(r["status"], "failed")
        self.assertTrue((self.src / "EMPTY" / "BatchData").exists())

    def test_backup_keeps_source_in_dry_run(self):
        b = self.batch()
        before = tree_hashes(Path(b["path"]))
        r = self.svc.run_backup(b, delete_source=False)
        self.assertEqual(r["status"], "completed")
        self.assertFalse(r["source_deleted"])
        self.assertEqual(tree_hashes(Path(b["path"])), before)
        row = self.svc.db.get_backup(r["backup_id"])
        self.assertEqual(row["verification_result"], "passed")
        self.assertTrue(Path(row["archive_path"]).is_file())
        self.assertGreater(row["compression_ratio"], 0)
        self.assertFalse(list(self.work.glob("*")))      # work area cleaned

    def test_backup_delete_then_full_restore_is_identical(self):
        b = self.batch()
        before = tree_hashes(Path(b["path"]))
        r = self.svc.run_backup(b, delete_source=True)
        self.assertTrue(r["source_deleted"])
        self.assertFalse(Path(b["path"]).exists())
        out = self.tmp / "restore"
        res = self.svc.restore(r["backup_id"], out)
        self.assertEqual(res["status"], "completed", res)
        self.assertEqual(tree_hashes(out / "BatchData"), before)
        self.assertTrue((out / "BatchData" / "empty_sub").is_dir())    # empty dirs preserved

    def test_delete_blocked_when_server_not_allowing(self):
        self.svc.allow_delete = False
        b = self.batch()
        r = self.svc.run_backup(b, delete_source=True)
        self.assertFalse(r["source_deleted"])
        self.assertTrue(Path(b["path"]).exists())

    def test_destination_unavailable_keeps_source(self):
        shutil.rmtree(self.dest)
        b = self.batch()
        r = self.svc.run_backup(b, delete_source=True)
        self.assertEqual(r["status"], "failed")
        self.assertIn("unavailable", r["error"])
        self.assertTrue(Path(b["path"]).exists())

    def test_verification_failure_keeps_source_and_cleans_up(self):
        b = self.batch()
        real = core.verify_archive

        def corrupting(path, inv, *a, **k):          # flip bytes in the archive before verifying
            data = bytearray(Path(path).read_bytes())
            data[len(data) // 3] ^= 0xFF
            Path(path).write_bytes(bytes(data))
            return real(path, inv, *a, **k)
        core.verify_archive = corrupting
        try:
            r = self.svc.run_backup(b, delete_source=True)
        finally:
            core.verify_archive = real
        self.assertEqual(r["status"], "failed")
        self.assertTrue(Path(b["path"]).exists())
        self.assertFalse(list(self.dest.glob("*.zip")))
        self.assertEqual(self.svc.db.get_backup(r["backup_id"])["verification_result"], "failed")

    def test_unreadable_file_keeps_source(self):
        b = self.batch()
        orig = core.build_inventory

        def boom(*a, **k):
            raise core.BackupError("Cannot read x.png: Permission denied", "inventory")
        core.build_inventory = boom
        try:
            r = self.svc.run_backup(b, delete_source=True)
        finally:
            core.build_inventory = orig
        self.assertEqual(r["status"], "failed")
        self.assertTrue(Path(b["path"]).exists())

    def test_source_changed_during_backup_not_deleted(self):
        b = self.batch()
        orig = self.svc._delete_source

        def touch_then_delete(bdir, inv):
            (bdir / "late_file.png").write_bytes(b"new")
            (bdir / "front" / "img_0000.png").write_bytes(b"modified")
            return orig(bdir, inv)
        self.svc._delete_source = touch_then_delete
        r = self.svc.run_backup(b, delete_source=True)
        self.assertEqual(r["status"], "completed")
        self.assertFalse(r["source_deleted"])
        self.assertTrue(Path(b["path"]).exists())

    def test_archive_survives_unexpected_error_after_success(self):
        b = self.batch()

        def boom(bdir, inv):
            raise RuntimeError("simulated crash during cleanup")
        self.svc._delete_source = boom
        r = self.svc.run_backup(b, delete_source=True)
        self.assertEqual(r["status"], "completed")
        row = self.svc.db.get_backup(r["backup_id"])
        self.assertEqual(row["status"], "completed")
        self.assertTrue(Path(row["archive_path"]).is_file())     # archive must NOT be deleted

    def test_no_silent_overwrite_at_destination(self):
        b = self.batch()
        r1 = self.svc.run_backup(b, force=True)
        name = self.svc.db.get_backup(r1["backup_id"])["archive_name"]
        placed = self.svc._place(self._tmpzip(), name, lambda *a: None)
        self.assertNotEqual(placed.name, name)
        self.assertTrue((self.dest / name).exists())

    def _tmpzip(self):
        p = self.tmp / "x.zip"
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("a", "b")
        return p

    def test_already_backed_up_is_skipped(self):
        b = self.batch()
        self.svc.run_backup(b)
        self.assertEqual(self.svc.discover()["batches"][0]["status"], "already_backed_up")
        self.assertEqual(self.svc.run_backup(self.batch())["status"], "skipped")

    def test_image_check_flags_truncated(self):
        self.assertTrue(core.check_image("a.jpg", 10, b"\xff\xd8abc", b"abcdef", None))
        self.assertTrue(core.check_image("a.png", 10, b"nope", b"x", None))
        self.assertFalse(core.check_image("a.jpg", 10, b"\xff\xd8abc", b"abc\xff\xd9", None))


class RestoreTests(Base):
    def setUp(self):
        super().setUp()
        b = self.batch()
        self.before = tree_hashes(Path(b["path"]))
        self.bid = self.svc.run_backup(b)["backup_id"]

    def test_selected_restore_preserves_structure(self):
        pick = [p for p in self.before if p.endswith(".png")][:2]
        out = self.tmp / "sel"
        r = self.svc.restore(self.bid, out, files=pick)
        self.assertEqual(r["status"], "completed")
        for p in pick:
            self.assertEqual(hashlib.sha256((out / "BatchData" / p).read_bytes()).hexdigest(), self.before[p])
        self.assertEqual(len(tree_hashes(out)), 2)

    def test_no_silent_overwrite_new_folder_skip_abort(self):
        out = self.tmp / "o"
        pick = [next(iter(self.before))]
        self.svc.restore(self.bid, out, files=pick)
        existing = out / "BatchData" / pick[0]
        existing.write_bytes(b"operator edits")
        r = self.svc.restore(self.bid, out, files=pick, conflict="new_folder")
        self.assertNotEqual(Path(r["target_folder"]).name, "BatchData")
        self.assertEqual(existing.read_bytes(), b"operator edits")
        r = self.svc.restore(self.bid, out, files=pick, conflict="skip")
        self.assertEqual(len(r["skipped"]), 1)
        r = self.svc.restore(self.bid, out, files=pick, conflict="abort")
        self.assertEqual(r["status"], "failed")
        self.assertEqual(existing.read_bytes(), b"operator edits")

    def test_missing_file_reported(self):
        r = self.svc.restore(self.bid, self.tmp / "m", files=["nope.png"])
        self.assertEqual(r["status"], "failed")
        self.assertEqual(r["failed"][0]["file"], "nope.png")

    def test_corrupt_archive_refused_full_restore(self):
        row = self.svc.db.get_backup(self.bid)
        p = Path(row["archive_path"])
        data = bytearray(p.read_bytes()); data[len(data) // 2] ^= 0xFF; p.write_bytes(bytes(data))
        r = self.svc.restore(self.bid, self.tmp / "c")
        self.assertEqual(r["status"], "failed")
        self.assertFalse((self.tmp / "c" / "BatchData").exists())

    def test_missing_archive(self):
        Path(self.svc.db.get_backup(self.bid)["archive_path"]).unlink()
        self.assertEqual(self.svc.restore(self.bid, self.tmp / "z")["status"], "failed")

    def test_path_traversal_rejected(self):
        with self.assertRaises(core.BackupError):
            core.Service._safe_target(self.tmp / "base", "../evil.txt")

    def test_destination_whitespace_and_quotes_tolerated(self):
        out = self.tmp / "padded"
        r = self.svc.restore(self.bid, f'  "{out}" ')
        self.assertEqual(r["status"], "completed", r)
        self.assertTrue((out / "BatchData").is_dir())

    def test_restore_logged(self):
        self.svc.restore(self.bid, self.tmp / "l")
        rows = self.svc.db.list_restores()
        self.assertEqual(rows[0]["mode"], "full")
        self.assertEqual(rows[0]["status"], "completed")


if __name__ == "__main__":
    unittest.main()
