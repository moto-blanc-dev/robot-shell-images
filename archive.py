# SPDX-License-Identifier: GPL-3.0-or-later
"""Read the Robot Shell installer catalog and validate its LineageOS images."""

from compression import zstd
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile

IMAGES = ("system.img", "vendor.img")
STAMP = "robot-lineage-version.txt"
MANIFEST = "https://raw.githubusercontent.com/moto-blanc-dev/moto-blanc-installer/main/manifest.json"
BASE = "https://blanc-ota.hcgstudio.com/robot-shell/moto-blanc/"
VARIANTS = ("vanilla", "gapps")
MAX_ARCHIVE = 4 << 30
LIMITS = {"system.img": 6 << 30, "vendor.img": 1 << 30, STAMP: 4096}


def _free(path):
    # Leave room for state, logs and Linux itself on the shared root filesystem.
    return shutil.disk_usage(path).free - (128 << 20)


def _open(path, limit):
    src = os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb")
    info = os.fstat(src.fileno())
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
        src.close()
        raise ValueError(f"Invalid file type or size: {path}")
    return src


def _stamp(directory):
    with _open(directory / STAMP, LIMITS[STAMP]) as src:
        lines = src.read(LIMITS[STAMP] + 1).decode().splitlines()
    data = {}
    for line in lines:
        key, _, value = line.partition("=")
        if not key or not value or key in data:
            raise ValueError(f"Malformed or duplicate field in {STAMP}")
        data[key] = value
    return data


def metadata(directory: Path) -> dict[str, str]:
    try:
        return _stamp(directory)
    except FileNotFoundError:
        return {}


def verify(directory: Path) -> dict:
    data = metadata(directory)
    for name in IMAGES:
        with _open(directory / name, LIMITS[name]) as src:
            if hashlib.file_digest(src, "sha256").hexdigest() != data.get(name):
                raise ValueError(f"Missing or incorrect SHA-256 for {name}")
    return data


def _curl(url, limit, timeout, output=subprocess.PIPE):
    progress = "--progress-bar" if output != subprocess.PIPE and sys.stderr.isatty() else "--silent"
    return subprocess.run([
        "curl", "--disable", "--fail", progress, "--show-error", "--proto", "=https",
        "--connect-timeout", "20", "--max-time", str(timeout), "--max-filesize", str(limit),
        url,
    ], check=True, timeout=timeout + 5, stdout=output).stdout


def _checksum(digest):
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-fA-F]{64}", digest):
        raise ValueError("Invalid SHA-256")
    return digest.lower()


def _filename(version, variant):
    if variant not in VARIANTS or not re.fullmatch(r"23\.2-[0-9]{8}", version):
        raise ValueError("Invalid LineageOS version or variant")
    datetime.strptime(version, "23.2-%Y%m%d")
    return f"lineage-23.2-moto-blanc-{variant}-{version[-8:]}.tar.zst"


def release(manifest: Path | None, variant: str) -> dict:
    if manifest is None:
        content = _curl(MANIFEST, 1 << 20, 60)
    else:
        with _open(manifest, 1 << 20) as src:
            content = src.read(1 << 20)
    try:
        catalog = json.loads(content)
        if catalog["schema_version"] != 1:
            raise ValueError("Unsupported installer catalog")
        desktop, = (d for d in catalog["desktops"] if d["id"] == "robot-shell")
        entry, = (e for e in desktop["android_variants"] if e["id"] == variant)
        version = "23.2-" + entry["filename"].removesuffix(".tar.zst").split("-")[-1]
        filename = _filename(version, variant)
        if entry["filename"] != filename or entry["url"] != BASE + filename:
            raise ValueError("Unexpected Android image URL or filename")
        return dict(version=version, variant=variant, url=entry["url"], sha256=_checksum(entry["sha256"]))
    except (KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise ValueError("Invalid installer catalog") from exc


def download(entry: dict, dest: Path):
    filename = _filename(entry["version"], entry["variant"])
    if entry["url"] != BASE + filename:
        raise ValueError("Unexpected Android image URL")
    limit = min(MAX_ARCHIVE, _free(dest.parent))
    if limit <= 0:
        raise ValueError("Insufficient space for the Android download")
    with dest.open("xb") as out:
        _curl(entry["url"], limit, 3600, out)


class _ArchiveReader:
    """Hash exactly the bytes consumed by zstd, even for a mutable local file."""

    def __init__(self, src):
        self.src = src
        self.digest = hashlib.sha256()

    def read(self, size):
        block = self.src.read(size)
        if self.src.tell() > MAX_ARCHIVE:
            raise ValueError("Oversized archive")
        self.digest.update(block)
        return block


def _extract(stream, dest):
    # The release format is three plain tar members. Parse one fixed-size header
    # at a time so even an extension header cannot request unbounded memory.
    hashes = {}
    for _ in LIMITS:
        member = tarfile.TarInfo.frombuf(stream.read(512), "utf-8", "strict")
        name, size = member.name, member.size
        if (name in hashes or not 0 < size <= LIMITS.get(name, 0)
                or member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE)):
            raise ValueError("Unexpected, duplicate or oversized archive member")
        if size > _free(dest):
            raise ValueError(f"Insufficient space for {name}")
        digest = hashlib.sha256()
        with (dest / name).open("xb") as out:
            remaining = size
            while remaining:
                chunk = stream.read(min(remaining, 1 << 20))
                if not chunk:
                    raise ValueError("Truncated archive member")
                digest.update(chunk)
                out.write(chunk)
                remaining -= len(chunk)
            out.flush()
            os.fchmod(out.fileno(), 0o644)
            os.fsync(out.fileno())
        hashes[name] = digest.hexdigest()
        stream.read(-size % 512)
    trailer = stream.read((1 << 20) + 1)
    if not 1024 <= len(trailer) <= 1 << 20 or any(trailer):
        raise ValueError("Extra members or invalid archive trailer")
    return hashes


def unpack(path: Path, dest: Path, sha256: str) -> dict:
    """Extract into an empty, private staging directory. Discard it on error."""
    sha256 = _checksum(sha256)
    try:
        with _open(path, MAX_ARCHIVE) as src:
            reader = _ArchiveReader(src)
            with zstd.open(reader, "rb") as stream:
                hashes = _extract(stream, dest)
            if reader.digest.hexdigest() != sha256:
                raise ValueError("Android archive SHA-256 mismatch")
    except (tarfile.TarError, zstd.ZstdError, EOFError) as exc:
        raise ValueError(f"Invalid Android archive: {exc}") from exc
    data = _stamp(dest)
    if data.get("build_type") != "user":
        raise ValueError("Incorrect Android build type")
    _filename(data.get("version", ""), data.get("variant"))
    allowed = {"device", "variant", "version", "build_type", *IMAGES}
    if data["variant"] == "gapps":
        allowed.add("gapps")
    if data.keys() - allowed:
        raise ValueError(f"Unexpected fields in {STAMP}")
    for name in IMAGES:
        if hashes[name] != data.get(name):
            raise ValueError(f"Missing or incorrect SHA-256 for {name}")
    return data
