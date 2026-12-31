# SPDX-License-Identifier: GPL-3.0-or-later
"""Exercise the real on-disk transaction with no running system or privileges."""

from contextlib import redirect_stderr, redirect_stdout
import fcntl
import hashlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import call, patch

import archive
import boot
import images


def put_pair(directory, version):
    directory.mkdir(exist_ok=True)
    stamp = f"version={version}\nvariant=vanilla\ndevice=moto-blanc\nbuild_type=user\n"
    for name in archive.IMAGES:
        data = (name + version).encode()
        (directory / name).write_bytes(data)
        stamp += f"{name}={hashlib.sha256(data).hexdigest()}\n"
    (directory / archive.STAMP).write_text(stamp)
    return archive.verify(directory)


OLD, NEW, OTHER = "23.2-20261230", "23.2-20261231", "23.2-20270101"


class ImageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.boot_id = self.base / "boot_id"
        self.boot_id.write_text("1")
        self.store = images.Store(self.base)
        put_pair(self.store.live, OLD)
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(redirect_stderr(io.StringIO()))
        for module in (images, boot):
            self.enterContext(patch.object(module, "BOOT_ID", self.boot_id))
        self.idle = self.enterContext(patch.object(boot, "require_stopped"))
        self.configure = self.enterContext(patch.object(boot, "configure"))

    def stage(self, version=NEW):
        with patch.object(archive, "unpack", side_effect=lambda src, slot, digest: put_pair(slot, version)):
            self.store.stage(None, "b" * 64, "vanilla")

    def reboot(self):
        self.boot_id.write_text(str(int(self.boot_id.read_text()) + 1))
        self.store = images.Store(self.base)
        boot.activate(self.store)

    def assertLive(self, version):
        self.assertEqual(archive.verify(self.store.live)["version"], version)

    def test_no_live_activation_and_rollback(self):
        self.stage()
        self.configure.assert_not_called()
        self.idle.assert_not_called()
        boot.activate(self.store)
        self.assertLive(OLD)
        self.assertTrue(self.store.pending)
        self.configure.assert_called_once_with(False)
        self.reboot()
        self.assertLive(NEW)
        self.assertIsNone(self.store.pending)
        self.store.rollback()
        self.assertLive(NEW)
        self.reboot()
        self.assertLive(OLD)
        self.assertEqual(self.configure.call_args_list, [call(False), call(True), call(True)])

    def test_replace_cancel_and_retention(self):
        self.stage()
        self.reboot()
        self.stage(OTHER)
        with self.assertRaisesRegex(ValueError, "pending"):
            self.stage()
        self.store.cancel()
        self.store.rollback()
        self.store.cancel()
        self.stage(OTHER)
        self.reboot()
        self.assertLive(OTHER)
        self.assertEqual(archive.verify(self.store.slot(self.store.previous))["version"], NEW)
        self.assertFalse(self.store.slot("a").exists())

    def test_corrupt_slot(self):
        self.stage()
        (self.store.slot("a") / "vendor.img").write_bytes(b"bad")
        self.reboot()
        self.assertLive(OLD)
        self.assertIn("vendor.img", self.store.state["error"])
        self.configure.assert_called_once_with(False)

    def test_lost_slot(self):
        self.stage()
        shutil.rmtree(self.store.slot("a"))
        self.reboot()
        self.assertLive(OLD)
        self.assertIsNone(self.store.pending)
        self.assertTrue(self.store.state.get("error"))

    def test_interrupted_activation(self):
        self.stage()
        boot.exchange(self.store, self.store.slot("a"))
        with self.assertRaisesRegex(ValueError, "recovery"):
            self.store.cancel()
        self.reboot()
        self.assertLive(OLD)
        self.assertIsNone(self.store.pending)
        self.configure.assert_called_once_with(True)

    def test_configuration_timeout_restores_previous_pair(self):
        self.stage()
        self.configure.side_effect = [subprocess.CalledProcessError(124, "timeout"), None]
        self.reboot()
        self.assertLive(OLD)
        self.assertTrue(self.store.state.get("error"))
        self.assertEqual(self.configure.call_args_list, [call(True), call(True)])

    def test_uncertain_container_never_swaps(self):
        self.stage()
        self.idle.side_effect = subprocess.TimeoutExpired("lxc-info", 5)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.reboot()
        self.configure.assert_not_called()
        self.assertLive(OLD)
        self.assertTrue(self.store.pending)

    def test_staging_failure_preserves_pair(self):
        with patch.object(archive, "unpack", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.store.stage(None, "c" * 64, "vanilla")
        self.assertFalse(self.store.slot("a").exists())
        self.assertLive(OLD)
        self.configure.assert_not_called()

    def test_rebuild_and_downgrade(self):
        self.stage()
        self.reboot()
        current = archive.metadata(self.store.live)
        hashes = {k: current[k] for k in archive.IMAGES}
        entry = dict(version=NEW, variant="vanilla", images=hashes, sha256="b" * 64)
        self.assertFalse(self.store.available(entry))
        self.assertTrue(self.store.available(entry, reinstall=True))
        self.assertFalse(self.store.available({**entry, "sha256": "a" * 64}))
        rebuilt = {**hashes, "vendor.img": "a" * 64}
        self.assertTrue(self.store.available({**entry, "images": rebuilt}))
        self.assertFalse(self.store.available({**entry, "version": OLD}, reinstall=True))

    def test_incomplete_init_restores_previous_pair(self):
        self.stage()
        self.configure.side_effect = [ValueError("missing stamp"), None]
        self.reboot()
        self.assertLive(OLD)
        self.assertIn("missing stamp", self.store.state["error"])

    def test_rollback_available_even_if_current_hash_is_bad(self):
        self.stage()
        self.reboot()
        (self.store.live / "vendor.img").write_bytes(b"damaged")
        self.store.rollback()
        self.reboot()
        self.assertLive(OLD)

    def test_reject_replaced_pair_with_self_consistent_hashes(self):
        self.stage()
        put_pair(self.store.slot("a"), OTHER)
        self.reboot()
        self.assertLive(OLD)
        self.assertIsNone(self.store.pending)

    def test_concurrent_command_fails_immediately(self):
        fd = os.open(self.base, os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with self.assertRaisesRegex(ValueError, "Another image operation"):
            with images.locked(self.base, write=False):
                self.fail("lock not enforced")

    def test_wrong_download_not_queued(self):
        entry = dict(variant="vanilla", version=NEW, sha256="a" * 64)
        with patch.object(archive, "download") as download, patch.object(
                archive, "unpack", return_value=dict(variant="gapps", version=NEW)):
            with self.assertRaisesRegex(ValueError, "variant"):
                self.store.stage(None, entry["sha256"], "vanilla", entry)
        download.assert_called_once()
        self.assertLive(OLD)
        self.assertIsNone(self.store.pending)


class GuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "lxc/waydroid").mkdir(parents=True)
        self.mounts = self.root / "mountinfo"
        self.mounts.write_text("")
        self.enterContext(patch.multiple(boot, WAYDROID=self.root, MOUNTS=self.mounts))
        self.run = self.enterContext(patch.object(subprocess, "run"))

    def test_only_explicitly_stopped_is_safe(self):
        for status in ("RUNNING", "FROZEN", "STOPPING", "", "UNKNOWN"):
            with self.subTest(status=status), self.assertRaises(ValueError):
                self.run.side_effect = [subprocess.CompletedProcess([], 0, out)
                                        for out in ("inactive", status)]
                boot.require_stopped()
        self.run.side_effect = [subprocess.CompletedProcess([], 0, "active")]
        with self.assertRaises(ValueError):
            boot.require_stopped()
        self.assertTrue(all(c.kwargs["timeout"] <= 5 for c in self.run.call_args_list))

    def test_residual_mount(self):
        self.mounts.write_text(f"1 0 0:1 / {self.root}/rootfs/vendor rw - ext4 /dev/loop0 rw\n")
        self.run.side_effect = [subprocess.CompletedProcess([], 0, out)
                                for out in ("inactive", "STOPPED")]
        with self.assertRaisesRegex(ValueError, "mount"):
            boot.require_stopped()

    def test_init_cannot_autoactivate_container_and_false_success_rejected(self):
        with self.assertRaisesRegex(ValueError, "initialize"):
            boot.configure(True)
        cmd = self.run.call_args.args[0]
        self.assertEqual(cmd[0], "timeout")
        self.assertIn("--no-restart", cmd)
        self.assertEqual(self.run.call_args.kwargs["env"]["DBUS_SYSTEM_BUS_ADDRESS"],
                         "unix:path=/dev/null")
