"""T5: anchored resume must reject another workspace's recovery records."""
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests._harness import runtime
from tests.test_p2_recovery import _boom, _kill_recovery_caps

gg_fs = runtime("gg_fs")
gg_lock = runtime("gg_lock")
win = runtime("gg_winfs")


def snapshot(root: Path) -> dict[Path, bytes | None]:
    return {p.relative_to(root): None if p.is_dir() else p.read_bytes() for p in root.rglob("*")}


class AnchoredResumeCase(unittest.TestCase):
    # Exercise the shipped POSIX worker where supported. The Windows dispatch
    # row runs everywhere; it substitutes the pin, not the recovery routine.
    transports = ("posix", "windows-pin") if (
        sys.platform == "darwin" or sys.platform.startswith("linux")
    ) else ("windows-pin",)

    def _upgrade_foreign(self, root: Path, rid: str, transport: str):
        expected = gg_fs.identity(root, kind="directory")
        if transport == "posix":
            return gg_lock._upgrade_offline_anchored(
                root, offline_confirmed=True, expected_identity=expected, resume_id=rid)
        expected = dict(expected, platform="win32")
        pin = SimpleNamespace(path=root)
        with (
            patch.object(gg_lock, "sys", SimpleNamespace(platform="win32")),
            patch.object(win, "supported", return_value=True),
            patch.object(win, "Directory", return_value=nullcontext(pin)),
            patch.object(win, "pinned_identity", return_value=expected),
        ):
            return gg_lock._upgrade_offline_anchored(
                root, offline_confirmed=True, expected_identity=expected, resume_id=rid)

    def _assert_foreign_blocked(self, source: Path, target: Path, rid: str, transport: str) -> None:
        before = snapshot(source), snapshot(target)
        try:
            result = self._upgrade_foreign(target, rid, transport)
            self.assertEqual(
                (result["status"], result["reason"], result["commit_state"]),
                ("blocked", "target_changed", "not_committed"),
            )
            self.assertEqual((snapshot(source), snapshot(target)), before)
        finally:
            # A broken guard could enter recovery in-process and retain a handle.
            _kill_recovery_caps()

    def test_foreign_active_claim_blocks_without_writes(self) -> None:
        for transport in self.transports:
            with self.subTest(transport=transport), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                source, target = base / "source", base / "target"
                source.mkdir()
                target.mkdir()
                project = source / "project.json"
                project.write_bytes(b'{"schema_version":2,"revision":0}')
                shutil.copyfile(project, target / "project.json")
                with patch.object(gg_lock, "_FAULT", _boom("after_active")):
                    with self.assertRaisesRegex(RuntimeError, "fault:after_active"):
                        gg_lock.upgrade_offline(source, offline_confirmed=True)
                active = source / gg_lock.ACTIVE_NAME
                rid = json.loads(active.read_bytes())["recovery_id"]
                # Keep the real guard's identity, so the legacy check cannot
                # reject the fixture solely because a copy got a new inode.
                (source / gg_lock.RECOVERY_DIR).rename(target / gg_lock.RECOVERY_DIR)
                active.rename(target / gg_lock.ACTIVE_NAME)

                self._assert_foreign_blocked(source, target, rid, transport)

    def test_foreign_completed_claim_blocks_without_writes(self) -> None:
        for transport in self.transports:
            with self.subTest(transport=transport), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                source, target = base / "source", base / "target"
                source.mkdir()
                (source / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
                completed = gg_lock.upgrade_offline(source, offline_confirmed=True)
                self.assertEqual(completed["status"], "completed", completed)
                shutil.copytree(source, target)

                self._assert_foreign_blocked(source, target, completed["recovery_id"], transport)
