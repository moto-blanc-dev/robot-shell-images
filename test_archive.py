# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline tests of the installer catalog and compressed image input boundary."""

import hashlib
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import archive
import generate_manifest


def sha(data):
    return hashlib.sha256(data).hexdigest()


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.src = self.root / "image.tar.zst"
        self.out = self.root / "staging"
        self.out.mkdir()
        self.images = {"system.img": b"system", "vendor.img": b"vendor"}
        self.fields = dict(variant="vanilla", device="moto-blanc", version="23.2-20261231",
                           build_type="user")
        self.fields.update({name: sha(data) for name, data in self.images.items()})
        filename = "lineage-23.2-moto-blanc-vanilla-20261231.tar.zst"
        self.entry = dict(id="vanilla", filename=filename, url=archive.BASE + filename,
                          version=self.fields["version"], sha256="a" * 64,
                          images={k: self.fields[k] for k in archive.IMAGES})
        self.catalog = dict(schema_version=1, android_variants=[self.entry])

    def pack(self, *, first="system.img", kind=tarfile.REGTYPE, extra=False, suffix=""):
        stamp = "".join(f"{k}={v}\n" for k, v in self.fields.items()) + suffix
        members = [(first, b"system", kind), ("vendor.img", b"vendor", tarfile.REGTYPE),
                   (archive.STAMP, stamp.encode(), tarfile.REGTYPE)]
        if extra:
            members.append(("extra", b"unexpected", tarfile.REGTYPE))
        with tarfile.open(self.src, "w:zst") as tar:
            for name, data, member_type in members:
                info = tarfile.TarInfo(name)
                info.type = member_type
                info.mode = 0o7777
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return sha(self.src.read_bytes())

    def test_gapps_extract_and_verify(self):
        self.fields.update(variant="gapps", gapps="MindTheGapps")
        data = archive.unpack(self.src, self.out, self.pack().upper())
        self.assertEqual(data, self.fields)
        self.assertEqual(data, archive.verify(self.out))
        for path in self.out.iterdir():
            self.assertEqual(path.stat().st_mode & 0o7777, 0o644)
        (self.out / "vendor.img").write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "vendor.img"):
            archive.verify(self.out)

    def test_not_enough_disk_space(self):
        with patch("archive._free", return_value=1), self.assertRaisesRegex(ValueError, "space"):
            archive.unpack(self.src, self.out, self.pack())
        self.assertFalse(list(self.out.iterdir()))

    def test_bad_metadata_and_hashes(self):
        with self.assertRaisesRegex(ValueError, "Invalid SHA-256"):
            archive.unpack(self.src, self.out, "bad")
        for field, value in (("variant", "debug"), ("build_type", "eng"),
                             ("version", "23.2-20260231"), ("system.img", "0" * 64),
                             ("vendor.img", "1" * 64)):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as dest:
                with patch.dict(self.fields, {field: value}), self.assertRaises(ValueError):
                    archive.unpack(self.src, Path(dest), self.pack())
        with tempfile.TemporaryDirectory() as dest, self.assertRaises(ValueError):
            archive.unpack(self.src, Path(dest), self.pack(suffix="variant=gapps\n"))
        self.pack()
        with self.assertRaisesRegex(ValueError, "archive SHA-256"):
            archive.unpack(self.src, self.out, "0" * 64)

    def test_reject_nonrelease_members(self):
        for options in ({"first": "../escape"}, {"first": str(self.root / "escape")},
                        {"first": "vendor.img"}, {"kind": tarfile.SYMTYPE},
                        {"kind": tarfile.LNKTYPE}, {"kind": tarfile.FIFOTYPE}, {"extra": True},
                        {"suffix": "x" * 4096}):
            with self.subTest(options=list(options)), tempfile.TemporaryDirectory(dir=self.root) as dest:
                with self.assertRaises(ValueError):
                    archive.unpack(self.src, Path(dest), self.pack(**options))
                self.assertFalse((self.root / "escape").exists())

    def test_truncated_and_nonregular_inputs(self):
        self.pack()
        truncated = self.src.read_bytes()[:-1]
        self.src.write_bytes(truncated)
        with self.assertRaises(ValueError):
            archive.unpack(self.src, self.out, sha(truncated))
        link = self.root / "link"
        link.symlink_to(self.src)
        with self.assertRaises(OSError):
            archive.unpack(link, self.out, sha(truncated))
        os.mkfifo(self.root / "pipe")
        with self.assertRaises(ValueError):
            archive.unpack(self.root / "pipe", self.out, "0" * 64)

    def test_catalog_generation_and_consumption(self):
        paths = []
        for variant in archive.VARIANTS:
            self.fields["variant"] = variant
            self.src = self.root / archive.filename(self.fields["version"], variant)
            Path(str(self.src) + ".sha256").write_text(self.pack() + "  " + self.src.name)
            paths.append(self.src)
        with self.assertRaises(ValueError):
            generate_manifest.generate([paths[0], paths[0]])
        catalog = self.root / "manifest.json"
        catalog.write_text(json.dumps(generate_manifest.generate(paths)))
        for variant in archive.VARIANTS:
            result = archive.release(catalog, variant)
            self.assertEqual(result["variant"], variant)
            self.assertEqual(result["images"], self.entry["images"])

    def test_catalog_validation(self):
        for key, value in (("url", "https://example.org/other"), ("filename", "../other"),
                           ("sha256", "0"), ("images", {}), ("id", "gapps"), ("version", "23.2-20261230")):
            with self.subTest(key=key), patch.dict(self.entry, {key: value}):
                self.src.write_text(json.dumps(self.catalog))
                with self.assertRaises(ValueError):
                    archive.release(self.src, "vanilla")

    @patch("archive.subprocess.run")
    def test_bounded_https_fetch(self, run):
        run.return_value.stdout = json.dumps(self.catalog).encode()
        entry = archive.release(None, "vanilla")
        self.assertEqual(entry["version"], "23.2-20261231")
        self.assertEqual(run.call_args.args[0][-1], archive.BASE + "manifest.json")
        with patch("archive.sys.stderr.isatty", return_value=True):
            archive.download(entry, self.src)
        self.assertIn("--progress-bar", run.call_args.args[0])
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            args = call.args[0]
            self.assertEqual(args[:2], ["curl", "--disable"])
            self.assertIn("=https", args)
            self.assertIn("--max-filesize", args)
            self.assertIn("--max-time", args)
            self.assertGreater(call.kwargs["timeout"], 0)
