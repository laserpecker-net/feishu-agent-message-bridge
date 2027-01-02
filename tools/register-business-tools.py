"""Install reviewed aggregate tool definitions without opening a network connection."""

import argparse
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bridge import business_read as br, case_feed, gateway_tools as gt


def register(home, source, credential, apply=False):
    home = Path(home).resolve(strict=True)
    definitions = json.loads(br.private_file(source), object_pairs_hook=gt.wire.unique)
    if set(definitions) != {"route", "sites", "version"}:
        raise ValueError(gt.INVALID)
    profiles = br.profiles(home, time.time(), with_secrets=True)
    for entry in definitions["sites"]:
        configs = {case_feed.digest(p["config"]) for p in profiles if p["config"]["site"] == entry["site"]}
        if len(configs) != 1 or set(entry) != {"site", "tools"}:
            raise ValueError(gt.INVALID)
        entry["profile"] = configs.pop()
    definitions["binding"] = br.binding(home)
    token = br.private_file(credential)
    if not re.fullmatch(gt.wire.TOKEN_FORMAT, token):
        raise ValueError(gt.INVALID)
    with tempfile.TemporaryDirectory(prefix=".review-", dir=home) as folder:
        stage = Path(folder)
        for filename, raw in ((gt.FILE, json.dumps(definitions).encode()), (gt.TOKEN, token)):
            with (stage / filename).open("xb") as f:
                os.fchmod(f.fileno(), 0o600)
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
        access = gt.load(home, staging=stage)
        for p in profiles:
            if p["config"]["site"] in access["groups"]:
                gt.attach(access, p)
        if apply:
            if any(os.path.lexists(home / name) for name in (gt.FILE, gt.TOKEN)):
                raise FileExistsError
            os.link(stage / gt.TOKEN, home / gt.TOKEN)
            try:
                os.link(stage / gt.FILE, home / gt.FILE)
            except BaseException:
                if (home / gt.TOKEN).samefile(stage / gt.TOKEN):
                    (home / gt.TOKEN).unlink()
                raise
    return {site: [gt.name(i) for i in items.values()] for site, (_, items) in access["groups"].items()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("home", "source", "credential"):
        parser.add_argument("--" + field, type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        result = register(args.home, args.source.absolute(), args.credential.absolute(), args.apply)
    except FileExistsError:
        raise SystemExit("已有登记，请先撤销相关事项、检查在途任务与备份，不覆盖。")
    except (br.Unavailable, *br.READ_ERRORS):
        raise SystemExit(gt.INVALID)
    for site, labels in result.items():
        print(site, "、".join(labels))
    print("已登记，仍需本人按事项授权。" if args.apply else "仅检查，未登记。")
