#!/usr/bin/python3 -EsB
# SPDX-License-Identifier: GPL-3.0-or-later
"""Private entry point for robot-waydroid-init.service."""

import os
from pathlib import Path
import shutil
import subprocess
import sys

import archive
from images import BASE, BOOT_ID, check_directory, locked, sync_dir

WAYDROID = Path("/var/lib/waydroid")
CONFIGURE = "/usr/bin/robot-waydroid-configure"
MOUNTS = Path("/proc/self/mountinfo")


def require_stopped():
    def query(*args):
        return subprocess.run(args, check=True, timeout=5, text=True,
                              stdout=subprocess.PIPE).stdout.strip()

    if query("systemctl", "show", "-p", "ActiveState", "--value",
             "waydroid-container.service") not in ("inactive", "failed"):
        raise ValueError("Waydroid service is not stopped")
    lxc = WAYDROID / "lxc"
    if (lxc / "waydroid").exists():
        if query("lxc-info", "-P", lxc, "-n", "waydroid", "-sH") != "STOPPED":
            raise ValueError("Waydroid LXC is not stopped")
    for line in MOUNTS.read_text().splitlines():
        mount = Path(line.split()[4])
        if mount.is_relative_to(WAYDROID / "rootfs") or mount.is_relative_to(BASE / "images"):
            raise ValueError(f"Residual Waydroid mount: {mount}")


def configure(force):
    # Even GetSession can auto-activate waydroid-container over the system bus.
    # That service is ordered *after* us. Never wait on it or revive a session.
    args = ["timeout", "--kill-after=5s", "90s", CONFIGURE, "--no-restart"]
    stamp = WAYDROID / ".robot-lineage-version"
    if force:
        stamp.unlink(missing_ok=True)
        args.append("--force")
    env = dict(os.environ, DBUS_SYSTEM_BUS_ADDRESS="unix:path=/dev/null")
    subprocess.run(args, env=env, check=True)
    # The helper may exit 0 without initializing if binderfs is unavailable.
    if force and not stamp.is_file():
        raise ValueError("Waydroid did not initialize the selected images")


def exchange(store, slot):
    # RENAME_EXCHANGE keeps the entire pair and its version stamp together.
    subprocess.run(["mv", "-T", "--exchange", "--no-copy", store.live, slot], check=True)
    sync_dir(store.live.parent)
    sync_dir(store.root)


def activate(store):
    require_stopped()
    pending = store.pending
    if not pending or pending["boot"] == BOOT_ID.read_text().strip():
        configure(False)
        return

    name = pending["slot"]
    slot = store.slot(name)
    try:
        # A power loss after the exchange leaves the old inode in the slot.
        # Restore it instead of retrying a possibly unbootable image.
        if store.live.stat().st_ino != pending["original"]:
            raise ValueError("Interrupted image activation")
        check_directory(store.live)
        check_directory(slot)
        if slot.stat().st_ino != pending["target"] or archive.verify(slot) != pending["metadata"]:
            raise ValueError("Staged image set changed")
        require_stopped()
        exchange(store, slot)
        # Early installer archives preserved the builder's numeric file owner.
        # Keep unprivileged processes from modifying the saved pair or its hashes.
        for path in slot.iterdir():
            os.chown(path, os.geteuid(), os.getegid(), follow_symlinks=False)
            path.chmod(0o644)
        configure(True)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Image activation failed: {exc}", file=sys.stderr)
        require_stopped()
        if store.live.stat().st_ino == pending["original"]:
            configure(False)
        elif (store.live.stat().st_ino == pending["target"] and
              slot.stat().st_ino == pending["original"]):
            exchange(store, slot)
            configure(True)
        else:
            raise ValueError("Cannot identify the original image directory") from exc
        store.save({**store.state, "pending": None, "error": str(exc)})
        if name != store.previous:
            shutil.rmtree(slot, ignore_errors=True)
        return

    obsolete = store.previous
    store.save(dict(previous=name, sha256=pending["sha256"],
                    previous_sha256=store.state.get("sha256")))
    if obsolete and obsolete != name:
        shutil.rmtree(store.slot(obsolete), ignore_errors=True)
    print("Android images activated. Previous images retained for rollback.")


if __name__ == "__main__":
    with locked(BASE, write=True) as images:
        activate(images)
