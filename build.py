"""Build one reproducible zipapp per host. Only the builder requires PyYAML."""

import argparse
import io
import json
import zipfile
from pathlib import Path

from opskit.components import manifest
from opskit.config import load, name
from opskit.release import atomic, digest


def build(root, target, out):
    """target = <site>/<host>, read from config/sites/<site>/hosts/<host>.yaml."""
    site, _, host = target.partition("/")
    config = load(root / "config/sites" / name(site), host)
    items = {
        "host.json": json.dumps(config, sort_keys=True).encode(),
        "__main__.py": b"from opskit.cli import main\nraise SystemExit(main())\n",
    }
    meta, blobs = manifest(config)
    if blobs:
        items["files.json"] = meta
        items.update({"files" + p: body for p, body in sorted(blobs.items())})
    for file in sorted((root / "opskit").glob("*.py")):
        if file.name not in (
            "config.py",
            "components.py",
            "dashboards.py",
            "alerts.py",
            "__main__.py",
        ):
            items["opskit/" + file.name] = file.read_bytes()
    buf = io.BytesIO()
    buf.write(b"#!/usr/bin/python3 -I\n")
    with zipfile.ZipFile(buf, "w") as z:
        for path, body in items.items():
            z.writestr(zipfile.ZipInfo(path), body)
    out.mkdir(exist_ok=True, parents=True)
    p = out / f"opskit-{site}-{host}.pyz"
    atomic(p, buf.getvalue(), 0o755)
    return p, digest(buf.getvalue())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("target", help="<site>/<host>, e.g. example/web-01")
    args = parser.parse_args()
    p, h = build(Path(__file__).resolve().parent, args.target, Path("dist"))
    print(h, p)
