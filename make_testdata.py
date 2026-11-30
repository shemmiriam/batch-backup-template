"""Generate SYNTHETIC batches for development/demo (never touches real data).
   python make_testdata.py <empty target dir> [n_batches]"""
import os
import random
import struct
import sys
import zlib
from pathlib import Path


def png(w, h, rnd):
    raw = b"".join(b"\x00" + bytes(rnd.choice((0, 255)) if x % 7 == 0 else 200 for x in range(w * 3)) for _ in range(h))
    def chunk(t, d):
        c = struct.pack(">I", len(d)) + t + d
        return c + struct.pack(">I", zlib.crc32(t + d))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + \
        chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def fake_jpeg(size, rnd):
    return b"\xff\xd8\xff\xe0" + rnd.randbytes(size) + b"\xff\xd9"   # incompressible, like real JPEG data


def make(root: Path, n=20):
    rnd = random.Random(7)
    for i in range(1, n + 1):
        bdir = root / f"BATCH_{i:03d}" / "BatchData"
        for sub in ("front", "back"):
            (bdir / sub).mkdir(parents=True)
            for k in range(rnd.randint(3, 6)):
                (bdir / sub / f"img_{k:04d}.png").write_bytes(png(64, 64, rnd))
                (bdir / sub / f"scan_{k:04d}.jpg").write_bytes(fake_jpeg(rnd.randint(20_000, 80_000), rnd))
        (bdir / "batch.log").write_text("log line\n" * 500)
        (bdir / "empty_sub").mkdir()


if __name__ == "__main__":
    target = Path(sys.argv[1])
    if target.exists() and any(target.iterdir()):
        sys.exit("Refusing: target folder is not empty")
    make(target, int(sys.argv[2]) if len(sys.argv) > 2 else 20)
    print("created", target)
