#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Generate the shared R2 catalog from exactly one release archive per variant."""

import argparse
import json
from pathlib import Path
import tempfile

import archive


def generate(paths):
    entries = {}
    for path in paths:
        digest = Path(str(path) + ".sha256").read_text().split()[0].lower()
        with tempfile.TemporaryDirectory() as dest:
            data = archive.unpack(path, Path(dest), digest)
        variant, version = data["variant"], data["version"]
        if variant in entries or path.name != archive.filename(version, variant):
            raise ValueError(f"Duplicate variant or inconsistent release name: {path}")
        entries[variant] = dict(id=variant, version=version, filename=path.name,
                                url=archive.BASE + path.name, sha256=digest,
                                size=path.stat().st_size,
                                images={k: data[k] for k in archive.IMAGES})
    return {"schema_version": 1, "android_variants": [entries[v] for v in archive.VARIANTS]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", type=Path, nargs=len(archive.VARIANTS))
    parser.add_argument("-o", "--output", type=Path, default=Path("manifest.json"))
    args = parser.parse_args()
    manifest = generate(args.files)
    with tempfile.NamedTemporaryFile(mode="w", dir=args.output.parent, delete=False) as f:
        json.dump(manifest, f, indent=2)
        f.write("\n")
    Path(f.name).chmod(0o644)
    Path(f.name).replace(args.output)
