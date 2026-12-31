"""Provision a local, credential-free catalogue. Does not start any task."""

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bridge import business_read as br


def register(home, source, apply=False):
    home = Path(home).resolve(strict=True)
    dest = home / br.FILE
    settings = {
        "binding": br.binding(home),
        "version": br.VERSION,
        "profiles": json.loads(br.private_file(source)),
    }
    options = br.profiles(home, time.time(), candidate=settings)
    if not options:
        raise ValueError(br.INVALID)
    if apply:
        with tempfile.TemporaryDirectory(prefix=".business-", dir=home) as folder:
            staged = Path(folder) / br.FILE
            with staged.open("x") as f:
                os.fchmod(f.fileno(), 0o600)
                json.dump(settings, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.link(staged, dest)
    return options


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--home", required=True, type=Path)
    p.add_argument("--source", required=True, type=Path)
    p.add_argument("--apply", action="store_true")
    args = p.parse_args()
    try:
        entries = register(args.home, args.source.absolute(), args.apply)
    except FileExistsError:
        raise SystemExit("已登记，请先核对现有授权，不覆盖。")
    except (ValueError, OSError, TypeError):
        raise SystemExit(br.INVALID)
    for entry in entries:
        print(entry["label"], entry["tools"])
    print("已登记，仅在本人再次确认后读取。" if args.apply else "仅检查，未登记。")
