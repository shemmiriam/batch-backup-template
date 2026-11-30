"""Read-only check: is a restored folder identical to what is inside a backup archive?

  python verify_restore.py <archive.zip> <restored BatchData folder>

Compares relative paths and SHA-256 of every file. Writes nothing. Exit code 0 = identical.
"""
import hashlib
import sys
import zipfile
from pathlib import Path


def sha256(fh):
    h = hashlib.sha256()
    while chunk := fh.read(1 << 20):
        h.update(chunk)
    return h.hexdigest()


def main(archive, folder):
    folder = Path(folder)
    if not folder.is_dir():
        sys.exit(f"Restored folder not found: {folder}")
    with zipfile.ZipFile(archive) as zf:
        expected = {}
        for info in zf.infolist():
            if not info.is_dir():
                with zf.open(info) as fh:
                    expected[info.filename] = sha256(fh)
    actual = {}
    for p in sorted(folder.rglob("*")):
        if p.is_file():
            with open(p, "rb") as fh:
                actual[p.relative_to(folder).as_posix()] = sha256(fh)

    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    different = sorted(k for k in expected.keys() & actual.keys() if expected[k] != actual[k])
    print(f"archive: {len(expected)} files   restored folder: {len(actual)} files")
    for label, items in (("MISSING from restore", missing), ("EXTRA in restore", extra), ("DIFFERENT content", different)):
        for i in items:
            print(f"  {label}: {i}")
    if missing or extra or different:
        print("RESULT: NOT identical")
        sys.exit(1)
    print("RESULT: IDENTICAL - every path and SHA-256 matches the archive")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
