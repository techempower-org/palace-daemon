"""Which mempalace releases (>= the daemon's floor, requirements.txt) read MEMPALACE_MINE_CHECKPOINT_DIR, and which
modules of each reach the checkpoint store. Downloads wheels (no deps) from PyPI into a fresh dir, reads them as zips.
Usage: python3 scripts/mine-preview-wheel-matrix.py <workdir> [--floor 3.3.2]"""
import io
import json
import re
import sys
import urllib.request
import zipfile

floor = tuple(int(x) for x in (sys.argv[sys.argv.index("--floor") + 1] if "--floor" in sys.argv else "3.3.2").split("."))
meta = json.load(urllib.request.urlopen("https://pypi.org/pypi/mempalace/json", timeout=60))


def key(v):
    return tuple(int(x) for x in v.split(".") if x.isdigit())


rows = []
for v in sorted(meta["releases"], key=key):
    if key(v) < floor:
        continue
    whl = [f for f in meta["releases"][v] if f["filename"].endswith(".whl")]
    if not whl:
        rows.append((v, "no wheel", [], [], []))
        continue
    data = urllib.request.urlopen(whl[0]["url"], timeout=120).read()
    z = zipfile.ZipFile(io.BytesIO(data))
    env_mods, ckpt_mods, jc_mods, dry_cli = [], [], [], []
    for n in z.namelist():
        if not n.endswith(".py"):
            continue
        src = z.read(n).decode("utf-8", "replace")
        if "MEMPALACE_MINE_CHECKPOINT_DIR" in src:
            env_mods.append(n)
        if "jsonl_checkpoint" in src or n.endswith("jsonl_checkpoint.py"):
            jc_mods.append(n)
        if "--dry-run" in src and "mine" in src:
            dry_cli.append(n)
    rows.append((v, whl[0]["filename"] + " sha256:" + whl[0]["digests"]["sha256"], env_mods, jc_mods, dry_cli))
for v, st, e, j, d in rows:
    print(v, st, "| literal MEMPALACE_MINE_CHECKPOINT_DIR in:", e or "none", "| jsonl_checkpoint module or reference:", j or "none", "| --dry-run text in:", len(d), "files")
