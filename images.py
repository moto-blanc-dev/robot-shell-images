#!/usr/bin/python3 -EsB
# SPDX-License-Identifier: GPL-3.0-or-later
"""Manage the installed Robot Shell Android images. Changes apply on the next Linux boot."""

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import archive

BASE = Path("/usr/share/waydroid-extra")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
FILES = {*archive.IMAGES, archive.STAMP}


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def describe(info):
    version = info.get("version", "unversioned")
    return f"{info.get('variant', 'unknown')} {version}"


def version_key(version):
    if re.fullmatch(r"[0-9]+\.[0-9]+-[0-9]{8}", version):
        return tuple(map(int, re.split(r"[.-]", version)))
    return ()


def check_directory(path):
    st = path.lstat()
    if path.is_symlink() or not path.is_dir() or st.st_uid != os.geteuid() or st.st_mode & 0o022:
        raise ValueError(f"Unsafe image directory: {path}")
    if {p.name for p in path.iterdir()} != FILES:
        raise ValueError(f"Expected only system.img, vendor.img and {archive.STAMP} in {path}")
    for name in FILES:
        file = path / name
        if (file.is_symlink() or not file.is_file() or
                not file.stat().st_size or file.stat().st_nlink != 1):
            raise ValueError(f"Invalid image file: {file}")


class Store:
    def __init__(self, base):
        self.live = base / "images"
        self.root = base / ".robot-shell-images"
        self.state_file = self.root / "state.json"
        self.state = {}
        if self.state_file.exists():
            self.state = json.loads(self.state_file.read_text())
        self.previous = self.state.get("previous")
        self.pending = self.state.get("pending")

    def slot(self, name):
        if name not in ("a", "b"):
            raise ValueError("Invalid image slot")
        return self.root / name

    def save(self, state):
        tmp = self.root / "state.tmp"
        with tmp.open("w") as f:
            json.dump(state, f)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(self.state_file)
        self.state = state
        self.previous = state.get("previous")
        self.pending = state.get("pending")
        sync_dir(self.root)

    def status(self):
        print("Installed:", describe(archive.metadata(self.live)))
        if self.pending:
            print("Next boot:", describe(self.pending["metadata"]))
        if self.previous and not (self.pending and self.previous == self.pending["slot"]):
            print("Previous:", describe(archive.metadata(self.slot(self.previous))))
        if self.state.get("error"):
            print("Last update failed:", self.state["error"])

    def prepare(self):
        if self.pending:
            raise ValueError("A change is pending. Reboot or run 'robot-images cancel' first.")
        check_directory(self.live)
        self.root.mkdir(exist_ok=True, mode=0o755)
        sync_dir(self.root.parent)

    def queue(self, name, info):
        slot = self.slot(name)
        check_directory(slot)
        sync_dir(slot)
        pending = dict(slot=name, original=self.live.stat().st_ino, target=slot.stat().st_ino,
                       boot=BOOT_ID.read_text().strip(), metadata=info)
        self.save({**self.state, "pending": pending, "error": None})
        print(f"Staged {describe(info)}. Reboot Linux to apply. The current session is unchanged.")

    def stage(self, path, digest, variant, entry=None):
        self.prepare()
        archive.verify(self.live)
        # Never reuse the rollback directory for a new download.
        name = "b" if self.previous == "a" else "a"
        slot = self.slot(name)
        if slot.exists():
            shutil.rmtree(slot)
        slot.mkdir(mode=0o700)
        download = self.root / "download.tmp"
        try:
            if entry:
                download.unlink(missing_ok=True)
                archive.download(entry, download)
                path = download
            info = archive.unpack(path, slot, digest)
            if info["variant"] != variant or (entry and info["version"] != entry["version"]):
                raise ValueError("Image does not match selected variant or release")
            if entry and any(info[k] != entry["images"][k] for k in archive.IMAGES):
                raise ValueError("Image checksums do not match the published release")
            slot.chmod(0o755)
            self.queue(name, info)
        finally:
            download.unlink(missing_ok=True)
            if not self.pending:
                shutil.rmtree(slot, ignore_errors=True)

    def rollback(self):
        if not self.previous:
            raise ValueError("No previous images to restore")
        self.prepare()
        info = archive.verify(self.slot(self.previous))
        self.queue(self.previous, info)

    def cancel(self):
        if not self.pending:
            raise ValueError("No pending change")
        if self.live.stat().st_ino != self.pending["original"]:
            raise ValueError("An interrupted activation needs recovery on the next boot")
        name = self.pending["slot"]
        self.save({**self.state, "pending": None})
        if name != self.previous:
            shutil.rmtree(self.slot(name))
        print("Pending change cancelled.")

    def available(self, entry, reinstall=False):
        current = archive.metadata(self.live)
        print("Installed:", describe(current))
        print("Available:", describe(entry))
        if self.pending:
            print("Next boot:", describe(self.pending["metadata"]))
        version = current.get("version", "")
        if version_key(version) > version_key(entry["version"]):
            print("Installed version is newer. Use a trusted local archive for a downgrade.")
            return False
        if not reinstall and version == entry["version"] and current.get("variant") == entry["variant"]:
            if all(current.get(k) == entry["images"][k] for k in archive.IMAGES):
                print("Already on this version.")
                return False
            print("New build available for this version.")
        return True


@contextmanager
def locked(base, *, write):
    if write and os.geteuid() != 0:
        raise ValueError("Run this command as root")
    fd = os.open(base, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if write else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Another image operation is running") from None
        for path in (base, base / ".robot-shell-images"):
            if path.is_symlink() or (path.exists() and (path.stat().st_uid or path.stat().st_mode & 0o022)):
                raise ValueError(f"Unsafe image store: {path}")
        yield Store(base)
    finally:
        os.close(fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    subs.add_parser("status", help="show installed, pending and previous images")
    subs.add_parser("verify", help="verify installed image checksums")
    subs.add_parser("rollback", help="restore the previous pair on next boot")
    subs.add_parser("cancel", help="cancel a pending update or rollback")
    check = subs.add_parser("check", help="check the Robot Shell image manifest")
    update = subs.add_parser("update", help="download and stage a release for the next Linux boot")
    local = subs.add_parser("install", help="stage a trusted local .tar.zst for the next Linux boot")
    for p in (check, update, local):
        p.add_argument("--variant", choices=archive.VARIANTS, help="default: installed variant")
    for p in (check, update):
        p.add_argument("--manifest", type=Path, help="use a trusted local image manifest")
    update.add_argument("--reinstall", action="store_true", help="allow reinstalling the same build")
    local.add_argument("file", type=Path)
    local.add_argument("--sha256", required=True, help="expected archive SHA-256")
    args = parser.parse_args()
    with locked(BASE, write=args.command not in ("status", "check", "verify")) as store:
        match args.command:
            case "status":
                store.status()
            case "verify":
                print("Verified:", describe(archive.verify(store.live)))
            case "rollback":
                store.rollback()
            case "cancel":
                store.cancel()
            case _:
                current = archive.metadata(store.live)
                variant = args.variant or current.get("variant")
                if variant not in archive.VARIANTS:
                    raise ValueError("Unknown installed variant. Specify --variant vanilla or --variant gapps.")
                if args.command == "install":
                    store.stage(args.file, args.sha256, variant)
                else:
                    entry = archive.release(args.manifest, variant)
                    available = store.available(entry, args.command == "update" and args.reinstall)
                    if args.command == "update" and available:
                        store.stage(None, entry["sha256"], variant, entry)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(f"robot-images: {exc}")
