"""Entry point:  python run.py --source <parent folder> --dest <backup folder> [--allow-delete]"""
import argparse
from pathlib import Path

from batchbackup.core import Service
from batchbackup.db import Database
from batchbackup.server import serve

ap = argparse.ArgumentParser(description="BatchData backup & restore utility")
ap.add_argument("--source", required=True, help="parent folder containing the batch folders")
ap.add_argument("--dest", required=True, help="backup destination folder")
ap.add_argument("--work", default=str(Path(__file__).parent / "work"), help="temporary work area for archives")
ap.add_argument("--db", default=str(Path(__file__).parent / "batchbackup.db"))
ap.add_argument("--level", type=int, default=6, choices=range(1, 10), help="deflate level (default 6)")
ap.add_argument("--port", type=int, default=8765)
ap.add_argument("--allow-delete", action="store_true",
                help="permit source deletion after verification (otherwise always dry-run)")
a = ap.parse_args()

serve(Service(Database(a.db), a.source, a.dest, a.work, allow_delete=a.allow_delete, level=a.level), port=a.port)
