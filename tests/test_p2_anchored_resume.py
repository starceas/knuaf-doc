"""T5: anchored resume must reject another workspace's recovery records."""
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests._harness import SCRIPTS, runtime
from tests.test_p2_recovery import _boom, _kill_recovery_caps

gg_fs = runtime("gg_fs")
gg_lock = runtime("gg_lock")
identity = gg_fs.identity


def snapshot(root: Path) -> dict[Path, bytes | None]:
    return {p.relative_to(root): None if p.is_dir() else p.read_bytes() for p in root.rglob("*")}


_POST_COMMIT_FAULT_WORKER = r"""
import sys
from pathlib import Path

scripts, verify_mode = sys.argv[1], sys.argv[2]
sys.path.insert(0, scripts)
import gg_fs
import gg_lock
import gg_lock_child

fired = {"value": False}
orig_read_bytes = gg_fs.read_bytes
orig_inspect = gg_lock._inspect


def fault(stage):
    if stage == "after_30-completed":
        fired["value"] = True
        raise OSError("injected post-commit io error")


def blocked_read_bytes(path):
    if fired["value"] and Path(path).name == "30-completed.json":
        raise PermissionError("injected receipt read denial")
    return orig_read_bytes(path)


def blocked_inspect(root):
    if fired["value"]:
        raise gg_fs.FsError("injected_inspect_denial")
    return orig_inspect(root)


gg_lock._FAULT = fault
if verify_mode == "receipt_unreadable":
    gg_fs.read_bytes = blocked_read_bytes
elif verify_mode == "inspect_blocked":
    gg_lock._inspect = blocked_inspect

sys.argv[1:] = sys.argv[-2:]
sys.exit(gg_lock_child.main())
"""


class AnchoredResumeCase(unittest.TestCase):
    # Exercise the shipped POSIX worker where supported. The Windows dispatch
    # row runs everywhere; it substitutes the pin, not the recovery routine.
    transports = ("posix", "windows-pin") if (
        sys.platform == "darwin" or sys.platform.startswith("linux")
    ) else ("windows-pin",)

    @contextmanager
    def _workspace_identities(self, transport: str, *roots: Path):
        # Translate only the workspace identities, both when a claim is
        # written and when a pin is checked. Leave all real file operations
        # on the host platform, including the nested Windows publication pins.
        def workspace_identity(path: Path, *, kind: str):
            actual = identity(path, kind=kind)
            if kind == "directory" and Path(path) in roots:
                return dict(actual, platform="win32")
            return actual

        boundary = (patch.object(gg_fs, "identity", side_effect=workspace_identity)
                    if transport == "windows-pin" else nullcontext())
        with boundary:
            yield

    def _resume(self, root: Path, rid: str, transport: str):
        expected = gg_fs.identity(root, kind="directory")
        with ExitStack() as boundary:
            if transport == "windows-pin":
                pin = SimpleNamespace(path=root)
                fake = SimpleNamespace(
                    supported=lambda: True,
                    Directory=lambda path: nullcontext(pin),
                    pinned_identity=lambda directory: gg_fs.identity(directory.path, kind="directory"),
                )
                boundary.enter_context(patch.object(gg_lock, "sys", SimpleNamespace(platform="win32")))
                boundary.enter_context(patch.object(gg_lock, "gg_winfs", fake))
                # This hook runs after a successful pin check. Recovery then
                # uses the real host platform and filesystem implementation.
                boundary.enter_context(patch.object(gg_lock, "_FAULT", lambda _: boundary.close()))
            return gg_lock._upgrade_offline_anchored(
                root, offline_confirmed=True, expected_identity=expected, resume_id=rid)

    def _interrupted(self, root: Path) -> str:
        with patch.object(gg_lock, "_FAULT", _boom("after_active")):
            with self.assertRaisesRegex(RuntimeError, "fault:after_active"):
                gg_lock.upgrade_offline(root, offline_confirmed=True)
        return json.loads((root / gg_lock.ACTIVE_NAME).read_bytes())["recovery_id"]

    def _assert_foreign_blocked(
        self, source: Path, target: Path, rid: str, transport: str,
    ) -> None:
        claim_path = target / gg_lock.RECOVERY_DIR / rid / "claim.json"
        claimed = json.loads(claim_path.read_bytes())["root_identity"]
        approved = gg_fs.identity(target, kind="directory")
        self.assertNotEqual(claimed["inode"], approved["inode"])
        self.assertEqual(dict(claimed, inode=approved["inode"]), approved)
        before = snapshot(source), snapshot(target)
        try:
            result = self._resume(target, rid, transport)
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
                with self._workspace_identities(transport, source, target):
                    rid = self._interrupted(source)
                    # Move the real guard so its identity remains valid.
                    (source / gg_lock.RECOVERY_DIR).rename(target / gg_lock.RECOVERY_DIR)
                    (source / gg_lock.ACTIVE_NAME).rename(target / gg_lock.ACTIVE_NAME)

                    self._assert_foreign_blocked(source, target, rid, transport)

    def test_foreign_completed_claim_blocks_without_writes(self) -> None:
        for transport in self.transports:
            with self.subTest(transport=transport), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                source, target = base / "source", base / "target"
                source.mkdir()
                (source / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
                with self._workspace_identities(transport, source, target):
                    completed = gg_lock.upgrade_offline(source, offline_confirmed=True)
                    self.assertEqual(completed["status"], "completed", completed)
                    shutil.copytree(source, target)

                    self._assert_foreign_blocked(source, target, completed["recovery_id"], transport)

    def test_renamed_workspace_can_resume_its_own_active_claim(self) -> None:
        for transport in self.transports:
            with self.subTest(transport=transport), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                source, moved = base / "source", base / "renamed"
                source.mkdir()
                (source / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
                with self._workspace_identities(transport, source, moved):
                    rid = self._interrupted(source)
                    source.rename(moved)
                    try:
                        result = self._resume(moved, rid, transport)
                        self.assertEqual((result["status"], result["commit_state"]),
                                         ("completed", "committed"), result)
                        self.assertFalse((moved / gg_lock.ACTIVE_NAME).exists())
                    finally:
                        _kill_recovery_caps()

    def test_unreadable_completed_claim_is_not_reported_uncommitted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
            with self._workspace_identities("windows-pin", root):
                completed = gg_lock.upgrade_offline(root, offline_confirmed=True)
                self.assertEqual(completed["status"], "completed", completed)
                rid = completed["recovery_id"]
                claim = root / gg_lock.RECOVERY_DIR / rid / "claim.json"
                before = snapshot(root)
                read_bytes = gg_fs.read_bytes

                for fail_on in (1, 2):
                    claim_reads = 0

                    def deny_claim(path: Path):
                        nonlocal claim_reads
                        if Path(path) == claim:
                            claim_reads += 1
                            if claim_reads == fail_on:
                                raise PermissionError("injected claim read failure")
                        return read_bytes(path)

                    with self.subTest(fail_on=fail_on), patch.object(
                        gg_fs, "read_bytes", side_effect=deny_claim,
                    ):
                        result = self._resume(root, rid, "windows-pin")
                        if fail_on == 1:
                            self.assertEqual(
                                (result["status"], result["reason"], result["commit_state"]),
                                ("blocked", "completed_chain_unverifiable", "indeterminate"),
                            )
                            self.assertIsNone(result["receipt_sha256"])
                        else:
                            self.assertEqual(
                                (result["status"], result["reason"], result["commit_state"]),
                                ("already_completed", None, "committed"),
                            )
                        self.assertEqual(snapshot(root), before)

    def test_completed_replay_returns_the_verified_receipt_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
            with self._workspace_identities("windows-pin", root):
                completed = gg_lock.upgrade_offline(root, offline_confirmed=True)
                self.assertEqual(completed["status"], "completed", completed)
                rid = completed["recovery_id"]
                receipt = Path(completed["receipt_path"])
                verified_sha = gg_fs.sha256_bytes(receipt.read_bytes())
                before = snapshot(root)
                read_bytes = gg_fs.read_bytes
                receipt_reads = 0

                def change_repeated_read(path: Path):
                    nonlocal receipt_reads
                    data, ident = read_bytes(path)
                    if Path(path) == receipt:
                        receipt_reads += 1
                        if receipt_reads > 1:
                            data += b"\n"
                    return data, ident

                with patch.object(gg_fs, "read_bytes", side_effect=change_repeated_read):
                    result = self._resume(root, rid, "windows-pin")

                self.assertEqual((result["status"], result["commit_state"], result["receipt_sha256"]),
                                 ("already_completed", "committed", verified_sha))
                self.assertEqual(snapshot(root), before)

    def _assert_completed_chain_unverifiable(self, root: Path, rid: str, transport: str) -> None:
        before = snapshot(root)
        result = self._resume(root, rid, transport)
        self.assertEqual(snapshot(root), before)
        self.assertEqual((result["status"], result["reason"], result["commit_state"]),
                         ("blocked", "completed_chain_unverifiable", "indeterminate"))
        self.assertIsNone(result["receipt_sha256"])

    def test_malformed_completed_claim_identity_is_indeterminate(self) -> None:
        for transport in self.transports:
            with self.subTest(transport=transport), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                (root / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
                with self._workspace_identities(transport, root):
                    completed = gg_lock.upgrade_offline(root, offline_confirmed=True)
                    self.assertEqual(completed["status"], "completed", completed)
                    rid = completed["recovery_id"]
                    rdir = root / gg_lock.RECOVERY_DIR / rid
                    path = rdir / "claim.json"
                    claim = json.loads(path.read_bytes())
                    valid = claim["root_identity"]
                    for recorded in ({}, dict(valid, platform="unknown"), dict(valid, kind="file"),
                                     dict(valid, device=-1), dict(valid, inode=True)):
                        with self.subTest(recorded=recorded):
                            claim["root_identity"] = recorded
                            payload = gg_fs.canonical_json_bytes(claim)
                            path.write_bytes(payload)
                            claim_sha = gg_fs.sha256_bytes(payload)
                            # Keep the receipt chain consistent so only the identity
                            # shape, not a broken hash link, can reject the replay.
                            prev = None
                            for stage in gg_lock.STAGES:
                                receipt_path = rdir / (stage + ".json")
                                receipt = json.loads(receipt_path.read_bytes())
                                receipt.update(claim_sha256=claim_sha, previous_sha256=prev)
                                payload = gg_fs.canonical_json_bytes(receipt)
                                receipt_path.write_bytes(payload)
                                prev = gg_fs.sha256_bytes(payload)

                            self._assert_completed_chain_unverifiable(root, rid, transport)

    def test_overdeep_completed_claim_is_indeterminate(self) -> None:
        for transport in self.transports:
            with self.subTest(transport=transport), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                (root / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
                with self._workspace_identities(transport, root):
                    completed = gg_lock.upgrade_offline(root, offline_confirmed=True)
                    self.assertEqual(completed["status"], "completed", completed)
                    rid = completed["recovery_id"]
                    path = root / gg_lock.RECOVERY_DIR / rid / "claim.json"
                    # 3.12+ C JSON scanner ignores the recursion limit; exceed its C-stack guard.
                    depth = 1_000_000
                    path.write_bytes(b'{"nested":' + b"[" * depth + b"0" + b"]" * depth + b"}")
                    with self.assertRaises(RecursionError):
                        json.loads(path.read_bytes())

                    self._assert_completed_chain_unverifiable(root, rid, transport)

    def _anchored_call(self, root: Path, rid: str | None, transport: str):
        expected = gg_fs.identity(root, kind="directory")
        with ExitStack() as boundary:
            if transport == "windows-pin":
                pin = SimpleNamespace(path=root)
                fake = SimpleNamespace(
                    supported=lambda: True,
                    Directory=lambda path: nullcontext(pin),
                    pinned_identity=lambda directory: gg_fs.identity(directory.path, kind="directory"),
                )
                boundary.enter_context(patch.object(gg_lock, "sys", SimpleNamespace(platform="win32")))
                boundary.enter_context(patch.object(gg_lock, "gg_winfs", fake))
                boundary.enter_context(
                    patch.object(
                        gg_lock, "_FAULT",
                        lambda stage: boundary.close() if stage == "anchored" else None,
                    )
                )
            return gg_lock._upgrade_offline_anchored(
                root, offline_confirmed=True, expected_identity=expected, resume_id=rid)

    def test_post_commit_io_error_classifies_commit_state(self) -> None:
        # I-01 across both POSIX worker and Windows-pin stand-in paths.
        for transport in self.transports:
            for mode in ("new", "resume"):
                for verify_mode in ("verifiable", "receipt_unreadable", "inspect_blocked"):
                    with self.subTest(
                        transport=transport, mode=mode, verify=verify_mode,
                    ), tempfile.TemporaryDirectory() as tmp:
                        root = Path(tmp).resolve()
                        (root / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
                        with self._workspace_identities(transport, root):
                            rid = self._interrupted(root) if mode == "resume" else None
                            if transport == "posix":
                                argv = (
                                    "-I", "-X", "utf8", "-c", _POST_COMMIT_FAULT_WORKER,
                                    str(SCRIPTS), verify_mode,
                                )
                                with patch.object(gg_lock, "_ANCHOR_CHILD_ARGV", argv):
                                    result = self._anchored_call(root, rid, transport)
                            else:
                                fired = {"value": False}
                                orig_read_bytes = gg_fs.read_bytes
                                orig_inspect = gg_lock._inspect

                                def post_fault(stage):
                                    if stage == "after_30-completed":
                                        fired["value"] = True
                                        raise OSError("injected post-commit io error")

                                def blocked_read_bytes(path):
                                    if fired["value"] and Path(path).name == "30-completed.json":
                                        raise PermissionError("injected receipt read denial")
                                    return orig_read_bytes(path)

                                def blocked_inspect(target):
                                    if fired["value"]:
                                        raise gg_fs.FsError("injected_inspect_denial")
                                    return orig_inspect(target)

                                with ExitStack() as faults:
                                    faults.enter_context(patch.object(gg_lock, "_FAULT", post_fault))
                                    if verify_mode == "receipt_unreadable":
                                        faults.enter_context(
                                            patch.object(gg_fs, "read_bytes", side_effect=blocked_read_bytes)
                                        )
                                    elif verify_mode == "inspect_blocked":
                                        faults.enter_context(
                                            patch.object(gg_lock, "_inspect", side_effect=blocked_inspect)
                                        )
                                    result = self._anchored_call(root, rid, transport)

                            self.assertEqual(result["status"], "blocked", result)
                            self.assertEqual(gg_lock._RECOVERY_CAPS, {})
                            out_rid = result["recovery_id"]
                            self.assertTrue((root / gg_lock.RECOVERY_DIR / out_rid / "30-completed.json").exists())
                            self.assertTrue((root / gg_lock.ACTIVE_NAME).exists())
                            if verify_mode == "verifiable":
                                self.assertEqual(result["commit_state"], "committed_cleanup_pending", result)
                            else:
                                self.assertEqual(result["commit_state"], "indeterminate", result)
                                self.assertTrue(
                                    result["reason"].startswith("commit_state_unverifiable:"),
                                    result,
                                )
                            # Resuming without process restart finishes cleanly.
                            finished = self._anchored_call(root, out_rid, transport)
                            self.assertEqual(
                                (finished["status"], finished["commit_state"]),
                                ("completed", "committed"),
                                finished,
                            )
                            self.assertFalse((root / gg_lock.ACTIVE_NAME).exists())

    def test_corrupted_completed_receipt_on_active_resume_is_indeterminate(self) -> None:
        # I-01 r1 across both POSIX worker and Windows-pin stand-in paths:
        # active recovery left after 30-completed whose receipt is tampered
        # to (a) ID-only dict, (b) JSON array [], or (c) deep JSON must
        # report blocked/indeterminate and preserve all on-disk evidence.
        cases = (
            ("ids_only_dict", "commit_state_unverifiable:stage_schema"),
            ("json_array", "commit_state_unverifiable:stage_schema"),
            ("deep_json", "commit_state_unverifiable:stage_receipt_unreadable"),
        )
        for transport in self.transports:
            for kind, expected_reason in cases:
                with self.subTest(
                    transport=transport, kind=kind,
                ), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp).resolve()
                    (root / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
                    with self._workspace_identities(transport, root):
                        if transport == "posix":
                            argv = (
                                "-I", "-X", "utf8", "-c", _POST_COMMIT_FAULT_WORKER,
                                str(SCRIPTS), "verifiable",
                            )
                            with patch.object(gg_lock, "_ANCHOR_CHILD_ARGV", argv):
                                first = self._anchored_call(root, None, transport)
                        else:
                            def post_fault(stage):
                                if stage == "after_30-completed":
                                    raise OSError("injected post-commit io error")

                            with patch.object(gg_lock, "_FAULT", post_fault):
                                first = self._anchored_call(root, None, transport)

                        self.assertEqual(
                            (first["status"], first["commit_state"]),
                            ("blocked", "committed_cleanup_pending"),
                            first,
                        )
                        self.assertEqual(gg_lock._RECOVERY_CAPS, {})
                        rid = first["recovery_id"]
                        rdir = root / gg_lock.RECOVERY_DIR / rid
                        active = root / gg_lock.ACTIVE_NAME
                        completed_path = rdir / "30-completed.json"
                        orig = json.loads(completed_path.read_bytes())

                        if kind == "ids_only_dict":
                            corrupted = json.dumps({
                                "recovery_id": orig["recovery_id"],
                                "current_workspace_id": orig["current_workspace_id"],
                            }).encode("utf-8")
                        elif kind == "json_array":
                            corrupted = b"[]"
                        else:
                            depth = 1_000_000
                            corrupted = b"[" * depth + b"0" + b"]" * depth
                        completed_path.write_bytes(corrupted)
                        before = snapshot(root)

                        resumed = self._anchored_call(root, rid, transport)
                        self.assertEqual(
                            (resumed["status"], resumed["commit_state"], resumed["reason"]),
                            ("blocked", "indeterminate", expected_reason),
                            resumed,
                        )
                        self.assertEqual(resumed["recovery_id"], rid)
                        self.assertEqual(gg_lock._RECOVERY_CAPS, {})
                        self.assertIn(str(rdir), resumed["preserved_paths"])
                        self.assertIn(str(active), resumed["preserved_paths"])
                        self.assertEqual(snapshot(root), before)

    def test_windows_pin_in_process_resume_after_quarantine_failure(self) -> None:
        # I-02: Windows-pin runs recovery in-process; failing at stage 10 must
        # release the guard while keeping disk records so same-process resume works.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
            (root / ".gg-lock").mkdir()
            (root / ".gg-lock" / "legacy.txt").write_bytes(b"old lock")
            with self._workspace_identities("windows-pin", root):
                orig_rename = gg_fs.rename_noreplace

                def fail_quarantine(src, dst, **kw):
                    if Path(dst).name == "original-lock":
                        return gg_fs.FsWriteResult(
                            "not_installed", "permission_denied", dst,
                            preserved_paths=[str(src)],
                        )
                    return orig_rename(src, dst, **kw)

                with patch.object(gg_fs, "rename_noreplace", side_effect=fail_quarantine):
                    first = self._anchored_call(root, None, "windows-pin")

                self.assertEqual(
                    (first["status"], first["reason"], first["commit_state"]),
                    ("blocked", "quarantine_failed:permission_denied", "not_committed"),
                )
                rid = first["recovery_id"]
                rdir = root / gg_lock.RECOVERY_DIR / rid
                self.assertEqual(gg_lock._RECOVERY_CAPS, {})
                self.assertTrue((root / gg_lock.ACTIVE_NAME).exists())
                self.assertTrue((rdir / "claim.json").exists())
                self.assertTrue((rdir / "00-prepared.json").exists())
                self.assertTrue((rdir / "guard").exists())

                # No process restart, no _kill_recovery_caps(): resume in-process.
                resumed = self._anchored_call(root, rid, "windows-pin")
                self.assertEqual(
                    (resumed["status"], resumed["reason"], resumed["commit_state"]),
                    ("completed", None, "committed"),
                    resumed,
                )
                self.assertEqual(gg_lock._RECOVERY_CAPS, {})
                self.assertFalse((root / gg_lock.ACTIVE_NAME).exists())
                self.assertEqual((rdir / "original-lock" / "legacy.txt").read_bytes(), b"old lock")
