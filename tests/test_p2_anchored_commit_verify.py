"""PR-2c: commit-point identity/protocol verification and Windows-pin RecursionError wrapping."""
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests._harness import SCRIPTS, runtime
from tests.test_p2_recovery import _boom, _kill_recovery_caps

gg_fs = runtime("gg_fs")
gg_lock = runtime("gg_lock")
REAL_IDENTITY = gg_fs.identity

# 3.12+ C JSON scanner ignores sys.getrecursionlimit(); exceed its C-stack guard.
_OVERDEEP_JSON = b"[" * 1_000_000 + b"0" + b"]" * 1_000_000

_POST_COMMIT_FAULT_WORKER = r"""
import sys

sys.path.insert(0, sys.argv[1])
import gg_lock
import gg_lock_child


def fault(stage):
    if stage == "after_30-completed":
        raise OSError("injected post-commit io error")


gg_lock._FAULT = fault
sys.argv[1:] = sys.argv[-2:]
sys.exit(gg_lock_child.main())
"""


def snapshot(root: Path) -> dict[Path, bytes | None]:
    return {
        p.relative_to(root): None if p.is_dir() else p.read_bytes()
        for p in root.rglob("*")
    }


def rechain_receipts(rdir: Path, claim_sha: str, updates: dict[str, dict] | None = None) -> None:
    """Rewrite stage receipts in rdir with a consistent claim_sha256/previous_sha256 chain."""
    updates = updates or {}
    prev = None
    for stage in gg_lock.STAGES:
        receipt_path = rdir / f"{stage}.json"
        receipt = json.loads(receipt_path.read_bytes())
        receipt["claim_sha256"] = claim_sha
        receipt["previous_sha256"] = prev
        if stage in updates:
            receipt.update(updates[stage])
        payload = gg_fs.canonical_json_bytes(receipt)
        receipt_path.write_bytes(payload)
        prev = gg_fs.sha256_bytes(payload)


class AnchoredCommitVerifyCase(unittest.TestCase):
    transports = ("posix", "windows-pin") if (
        sys.platform == "darwin" or sys.platform.startswith("linux")
    ) else ("windows-pin",)

    @contextmanager
    def _workspace_identities(self, transport: str, *roots: Path):
        def workspace_identity(path: Path, *, kind: str):
            actual = REAL_IDENTITY(path, kind=kind)
            if kind == "directory" and Path(path) in roots:
                return dict(actual, platform="win32")
            return actual

        boundary = (
            patch.object(gg_fs, "identity", side_effect=workspace_identity)
            if transport == "windows-pin" else nullcontext()
        )
        with boundary:
            yield

    def _anchored_call(
        self,
        root: Path,
        rid: str | None,
        transport: str,
        *,
        pin_events: list[str] | None = None,
    ):
        expected = gg_fs.identity(root, kind="directory")
        with ExitStack() as boundary:
            if transport == "windows-pin":
                pin = SimpleNamespace(path=root, handles=[701])

                @contextmanager
                def fake_directory(_path):
                    if pin_events is not None:
                        pin_events.append("enter")
                    try:
                        yield pin
                    finally:
                        if pin_events is not None:
                            pin_events.append("exit")

                fake = SimpleNamespace(
                    supported=lambda: True,
                    Directory=fake_directory,
                    pinned_identity=lambda directory: gg_fs.identity(directory.path, kind="directory"),
                    _pinned_filesystem_name=lambda _directory: "NTFS",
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
                root, offline_confirmed=True, expected_identity=expected, resume_id=rid,
            )

    def _make_post_30_workspace(self, root: Path) -> str:
        """Run recovery through 30-completed.json and stop before active cleanup."""
        (root / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')

        def fail_after_30(stage):
            if stage == "after_30-completed":
                raise OSError("injected post-commit io error")

        with patch.object(gg_lock, "_FAULT", fail_after_30):
            first = gg_lock.upgrade_offline(root, offline_confirmed=True)
        self.assertEqual(
            (first["status"], first["commit_state"]),
            ("blocked", "committed_cleanup_pending"),
            first,
        )
        self.assertEqual(gg_lock._RECOVERY_CAPS, {})
        rid = first["recovery_id"]
        self.assertTrue((root / gg_lock.RECOVERY_DIR / rid / "30-completed.json").exists())
        self.assertTrue((root / gg_lock.ACTIVE_NAME).exists())
        return rid

    def _interrupted_at_active(self, root: Path) -> str:
        with patch.object(gg_lock, "_FAULT", _boom("after_active")):
            with self.assertRaisesRegex(RuntimeError, "fault:after_active"):
                gg_lock.upgrade_offline(root, offline_confirmed=True)
        _kill_recovery_caps()
        return json.loads((root / gg_lock.ACTIVE_NAME).read_bytes())["recovery_id"]

    # --- Finding 1 (repro 가): foreign completed record must close as not_committed ---

    def test_foreign_completed_control_and_recovery_with_active_is_not_committed(self) -> None:
        # Carbon sec1 Finding 1 repro (가): foreign .gg-lock + .gg-recovery/<rid>
        # moved into an approved target that holds its own (or corrupt) active
        # marker triggers recovery_id_mismatch/active_corrupt before the
        # expected_identity check in _recovery_resume; _commit_point_verified
        # must never report committed_cleanup_pending for a foreign record.
        modes = (
            ("other_active", "recovery_id_mismatch"),
            ("corrupt_active", "active_corrupt"),
        )
        for transport in self.transports:
            for active_mode, expected_reason in modes:
                with self.subTest(
                    transport=transport, active_mode=active_mode,
                ), tempfile.TemporaryDirectory() as tmp:
                    base = Path(tmp).resolve()
                    source, target = base / "source", base / "target"
                    source.mkdir()
                    target.mkdir()
                    (source / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
                    (target / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
                    with self._workspace_identities(transport, source, target):
                        completed = gg_lock.upgrade_offline(source, offline_confirmed=True)
                        self.assertEqual(completed["status"], "completed", completed)
                        rid_foreign = completed["recovery_id"]

                        if active_mode == "other_active":
                            rid_target = self._interrupted_at_active(target)
                            self.assertNotEqual(rid_target, rid_foreign)
                        else:
                            (target / gg_lock.ACTIVE_NAME).write_bytes(b"{corrupt-active")

                        # Move on the same volume so directory_identity and guard_identity
                        # remain intact and _inspect reports ready/root_identity_mismatch.
                        (source / gg_lock.LOCK_DIR).rename(target / gg_lock.LOCK_DIR)
                        (target / gg_lock.RECOVERY_DIR).mkdir(exist_ok=True)
                        (source / gg_lock.RECOVERY_DIR / rid_foreign).rename(
                            target / gg_lock.RECOVERY_DIR / rid_foreign
                        )

                        inspected = gg_lock.inspect_lock(target)
                        self.assertEqual(
                            (inspected["structure"], inspected["reason"]),
                            ("ready", "root_identity_mismatch"),
                            inspected,
                        )
                        before = snapshot(target)
                        try:
                            result = self._anchored_call(target, rid_foreign, transport)
                        finally:
                            _kill_recovery_caps()

                        self.assertEqual(
                            (result["status"], result["commit_state"], result["reason"]),
                            ("blocked", "not_committed", expected_reason),
                            result,
                        )
                        self.assertEqual(result["recovery_id"], rid_foreign)
                        self.assertEqual(gg_lock._RECOVERY_CAPS, {})
                        self.assertEqual(snapshot(target), before)

    def test_foreign_completed_record_in_none_path_is_not_committed(self) -> None:
        # In the legacy None path too, moving a foreign completed .gg-lock and
        # .gg-recovery/<rid> into target must close as not_committed, never
        # committed_cleanup_pending.
        cases = (
            ("other_active", "recovery_id_mismatch"),
            ("matching_foreign_active", "root_identity_mismatch"),
        )
        for mode, expected_reason in cases:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                source, target = base / "source", base / "target"
                source.mkdir()
                target.mkdir()
                (target / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')

                if mode == "other_active":
                    (source / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
                    completed = gg_lock.upgrade_offline(source, offline_confirmed=True)
                    self.assertEqual(completed["status"], "completed", completed)
                    rid_foreign = completed["recovery_id"]
                    self._interrupted_at_active(target)
                    (source / gg_lock.LOCK_DIR).rename(target / gg_lock.LOCK_DIR)
                    (source / gg_lock.RECOVERY_DIR / rid_foreign).rename(
                        target / gg_lock.RECOVERY_DIR / rid_foreign
                    )
                else:
                    rid_foreign = self._make_post_30_workspace(source)
                    (source / gg_lock.LOCK_DIR).rename(target / gg_lock.LOCK_DIR)
                    (source / gg_lock.RECOVERY_DIR).rename(target / gg_lock.RECOVERY_DIR)
                    (source / gg_lock.ACTIVE_NAME).rename(target / gg_lock.ACTIVE_NAME)

                before = snapshot(target)
                result = gg_lock.upgrade_offline(
                    target, offline_confirmed=True, resume_id=rid_foreign,
                )
                self.assertEqual(
                    (result["status"], result["commit_state"], result["reason"]),
                    ("blocked", "not_committed", expected_reason),
                    result,
                )
                self.assertEqual(result["recovery_id"], rid_foreign)
                self.assertEqual(gg_lock._RECOVERY_CAPS, {})
                self.assertEqual(snapshot(target), before)

    # --- Finding 1 (repro 나): tampered protocol/guard after 30-completed is indeterminate ---

    def test_tampered_protocol_after_30_completed_is_indeterminate(self) -> None:
        # Carbon sec1 Finding 1 repro (나): on the same workspace after
        # 30-completed.json is written, tampering .gg-lock/protocol.json (or
        # replacing guard and updating protocol.json) must not be overwritten
        # back to committed_cleanup_pending by _commit_point_verified.
        tamper_modes = ("protocol_extra_field", "guard_and_protocol_repointed")
        all_paths = (*self.transports, "none")
        for transport in all_paths:
            for tamper in tamper_modes:
                with self.subTest(
                    transport=transport, tamper=tamper,
                ), tempfile.TemporaryDirectory() as tmp:
                    base = Path(tmp).resolve()
                    root = base / "ws"
                    root.mkdir()
                    with self._workspace_identities(transport, root):
                        rid = self._make_post_30_workspace(root)
                        proto_path = root / gg_lock.LOCK_DIR / gg_lock.PROTOCOL_NAME
                        proto = json.loads(proto_path.read_bytes())

                        if tamper == "protocol_extra_field":
                            proto["tampered"] = True
                            proto_path.write_bytes(gg_fs.canonical_json_bytes(proto))
                        else:
                            guard_path = root / gg_lock.LOCK_DIR / gg_lock.GUARD_NAME
                            old_guard_id = gg_fs.identity(guard_path, kind="file")
                            # Keep the old guard file outside root so the new guard
                            # receives a distinct inode on all filesystems.
                            guard_path.rename(base / "old-guard-keep")
                            guard_path.write_bytes(b"\x00")
                            new_guard_id = gg_fs.identity(guard_path, kind="file")
                            self.assertFalse(gg_fs.same_identity(old_guard_id, new_guard_id))
                            proto["guard_identity"] = new_guard_id
                            proto_path.write_bytes(gg_fs.canonical_json_bytes(proto))

                        inspected = gg_lock.inspect_lock(root)
                        self.assertEqual(
                            (inspected["structure"], inspected["reason"]),
                            ("ready", "recovery_active"),
                            inspected,
                        )
                        before = snapshot(root)
                        if transport == "none":
                            result = gg_lock.upgrade_offline(
                                root, offline_confirmed=True, resume_id=rid,
                            )
                        else:
                            result = self._anchored_call(root, rid, transport)

                        self.assertEqual(
                            (result["status"], result["commit_state"], result["reason"]),
                            ("blocked", "indeterminate", "commit_state_unverifiable:installed_protocol_mismatch"),
                            result,
                        )
                        self.assertEqual(result["recovery_id"], rid)
                        self.assertEqual(gg_lock._RECOVERY_CAPS, {})
                        self.assertIn(str(root / gg_lock.RECOVERY_DIR / rid), result["preserved_paths"])
                        self.assertIn(str(root / gg_lock.ACTIVE_NAME), result["preserved_paths"])
                        self.assertEqual(snapshot(root), before)

    def test_commit_point_verified_isolated_checks(self) -> None:
        # Isolate each individual verification condition in _commit_point_verified
        # so reverting any single check turns at least one subtest red.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()

            # 1. protocol_sha256 mismatch alone (same parsed JSON, non-canonical bytes).
            with self.subTest(check="protocol_sha256_bytes_mismatch"):
                root = base / "ws-proto-bytes"
                root.mkdir()
                rid = self._make_post_30_workspace(root)
                rdir = root / gg_lock.RECOVERY_DIR / rid
                proto_path = root / gg_lock.LOCK_DIR / gg_lock.PROTOCOL_NAME
                proto = json.loads(proto_path.read_bytes())
                non_canonical = json.dumps(proto, indent=2).encode("utf-8")
                self.assertNotEqual(non_canonical, proto_path.read_bytes())
                proto_path.write_bytes(non_canonical)
                self.assertIsNone(gg_lock._commit_point_verified(root, rdir))

            # 2. guard_identity mismatch alone (protocol_sha256 updated in receipts,
            #    only installed_guard_identity differs from live guard_identity).
            with self.subTest(check="guard_identity_mismatch_only"):
                root = base / "ws-guard-only"
                root.mkdir()
                rid = self._make_post_30_workspace(root)
                rdir = root / gg_lock.RECOVERY_DIR / rid
                guard_path = root / gg_lock.LOCK_DIR / gg_lock.GUARD_NAME
                old_guard_id = gg_fs.identity(guard_path, kind="file")
                guard_path.rename(base / "old-guard-isolated")
                guard_path.write_bytes(b"\x00")
                new_guard_id = gg_fs.identity(guard_path, kind="file")
                self.assertFalse(gg_fs.same_identity(old_guard_id, new_guard_id))
                proto_path = root / gg_lock.LOCK_DIR / gg_lock.PROTOCOL_NAME
                proto = json.loads(proto_path.read_bytes())
                proto["guard_identity"] = new_guard_id
                proto_bytes = gg_fs.canonical_json_bytes(proto)
                proto_path.write_bytes(proto_bytes)
                new_proto_sha = gg_fs.sha256_bytes(proto_bytes)
                claim_sha = gg_fs.sha256_bytes((rdir / "claim.json").read_bytes())
                rechain_receipts(
                    rdir,
                    claim_sha,
                    {
                        "20-installed": {
                            "installed_protocol_sha256": new_proto_sha,
                            "current_protocol_sha256": new_proto_sha,
                        },
                        "30-completed": {
                            "installed_protocol_sha256": new_proto_sha,
                            "current_protocol_sha256": new_proto_sha,
                        },
                    },
                )
                self.assertIsNone(gg_lock._commit_point_verified(root, rdir))

            # 3. proto.root_identity mismatch while claim.root_identity matches root
            #    (and receipts updated to match the tampered protocol hash).
            with self.subTest(check="proto_root_identity_mismatch_only"):
                root = base / "ws-proto-root"
                other = base / "other-dir-proto"
                root.mkdir()
                other.mkdir()
                rid = self._make_post_30_workspace(root)
                rdir = root / gg_lock.RECOVERY_DIR / rid
                proto_path = root / gg_lock.LOCK_DIR / gg_lock.PROTOCOL_NAME
                proto = json.loads(proto_path.read_bytes())
                proto["root_identity"] = gg_fs.identity(other, kind="directory")
                proto_bytes = gg_fs.canonical_json_bytes(proto)
                proto_path.write_bytes(proto_bytes)
                new_proto_sha = gg_fs.sha256_bytes(proto_bytes)
                claim_sha = gg_fs.sha256_bytes((rdir / "claim.json").read_bytes())
                rechain_receipts(
                    rdir,
                    claim_sha,
                    {
                        "20-installed": {
                            "installed_protocol_sha256": new_proto_sha,
                            "current_protocol_sha256": new_proto_sha,
                        },
                        "30-completed": {
                            "installed_protocol_sha256": new_proto_sha,
                            "current_protocol_sha256": new_proto_sha,
                        },
                    },
                )
                self.assertIsNone(gg_lock._commit_point_verified(root, rdir))

            # 4. Contradictory tamper: claim.root_identity altered to another valid
            #    dir while live protocol still names this root and recovery -> None.
            with self.subTest(check="claim_root_identity_contradicts_live_protocol"):
                root = base / "ws-claim-contra"
                other = base / "other-dir-claim"
                root.mkdir()
                other.mkdir()
                rid = self._make_post_30_workspace(root)
                rdir = root / gg_lock.RECOVERY_DIR / rid
                claim_path = rdir / "claim.json"
                claim = json.loads(claim_path.read_bytes())
                claim["root_identity"] = gg_fs.identity(other, kind="directory")
                claim_bytes = gg_fs.canonical_json_bytes(claim)
                claim_path.write_bytes(claim_bytes)
                rechain_receipts(rdir, gg_fs.sha256_bytes(claim_bytes))
                self.assertIsNone(gg_lock._commit_point_verified(root, rdir))

            # 5. Malformed claim.root_identity (invalid shape) -> None (indeterminate),
            #    never True and never False.
            with self.subTest(check="claim_root_identity_malformed"):
                root = base / "ws-claim-malformed"
                root.mkdir()
                rid = self._make_post_30_workspace(root)
                rdir = root / gg_lock.RECOVERY_DIR / rid
                claim_path = rdir / "claim.json"
                claim = json.loads(claim_path.read_bytes())
                valid = claim["root_identity"]
                for bad in ({}, dict(valid, inode=True), dict(valid, device=-1), dict(valid, kind="file")):
                    with self.subTest(bad=bad):
                        claim["root_identity"] = bad
                        claim_bytes = gg_fs.canonical_json_bytes(claim)
                        claim_path.write_bytes(claim_bytes)
                        rechain_receipts(rdir, gg_fs.sha256_bytes(claim_bytes))
                        self.assertIsNone(gg_lock._commit_point_verified(root, rdir))

    def test_commit_point_verified_catches_recursion_error_from_inspect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            rid = self._make_post_30_workspace(root)
            rdir = root / gg_lock.RECOVERY_DIR / rid
            proto_path = root / gg_lock.LOCK_DIR / gg_lock.PROTOCOL_NAME
            proto_path.write_bytes(_OVERDEEP_JSON)
            with self.assertRaises(RecursionError):
                json.loads(proto_path.read_bytes())
            self.assertIsNone(gg_lock._commit_point_verified(root, rdir))

    # --- Positive control: legitimate post-30 cleanup failure stays committed_cleanup_pending ---

    def test_valid_post_commit_cleanup_failure_remains_committed_cleanup_pending(self) -> None:
        # Legitimate post-30 active cleanup failure on the same intact folder
        # must still report committed_cleanup_pending (never downgraded to
        # indeterminate) across POSIX, Windows-pin, and legacy None paths.
        all_paths = (*self.transports, "none")
        for transport in all_paths:
            with self.subTest(transport=transport, mode="post_30_io_error"), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                (root / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
                with self._workspace_identities(transport, root):
                    if transport == "posix":
                        argv = (
                            "-I", "-X", "utf8", "-c", _POST_COMMIT_FAULT_WORKER,
                            str(SCRIPTS),
                        )
                        with patch.object(gg_lock, "_ANCHOR_CHILD_ARGV", argv):
                            result = self._anchored_call(root, None, transport)
                    elif transport == "windows-pin":
                        def post_fault(stage):
                            if stage == "after_30-completed":
                                raise OSError("injected post-commit io error")

                        with patch.object(gg_lock, "_FAULT", post_fault):
                            result = self._anchored_call(root, None, transport)
                    else:
                        def post_fault(stage):
                            if stage == "after_30-completed":
                                raise OSError("injected post-commit io error")

                        with patch.object(gg_lock, "_FAULT", post_fault):
                            result = gg_lock.upgrade_offline(root, offline_confirmed=True)

                    self.assertEqual(
                        (result["status"], result["commit_state"]),
                        ("blocked", "committed_cleanup_pending"),
                        result,
                    )
                    rid = result["recovery_id"]
                    self.assertEqual(gg_lock._RECOVERY_CAPS, {})
                    self.assertTrue((root / gg_lock.RECOVERY_DIR / rid / "30-completed.json").exists())
                    self.assertTrue((root / gg_lock.ACTIVE_NAME).exists())

                    if transport == "none":
                        finished = gg_lock.upgrade_offline(root, offline_confirmed=True, resume_id=rid)
                    else:
                        finished = self._anchored_call(root, rid, transport)
                    self.assertEqual(
                        (finished["status"], finished["commit_state"]),
                        ("completed", "committed"),
                        finished,
                    )
                    self.assertFalse((root / gg_lock.ACTIVE_NAME).exists())

        # Direct active unlink failure in _recovery_cleanup on windows-pin and None.
        for transport in ("windows-pin", "none"):
            with self.subTest(transport=transport, mode="active_unlink_failure"), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                (root / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
                orig_unlink = os.unlink
                failed = {"done": False}

                def fail_active_unlink(path, *args, **kwargs):
                    if str(path).endswith(gg_lock.ACTIVE_NAME) and not failed["done"]:
                        failed["done"] = True
                        raise OSError("simulated active unlink failure")
                    return orig_unlink(path, *args, **kwargs)

                with self._workspace_identities(transport, root):
                    with patch.object(os, "unlink", side_effect=fail_active_unlink):
                        if transport == "none":
                            result = gg_lock.upgrade_offline(root, offline_confirmed=True)
                        else:
                            result = self._anchored_call(root, None, transport)

                    self.assertEqual(
                        (result["status"], result["commit_state"], result["reason"]),
                        ("blocked", "committed_cleanup_pending", "cleanup_failed"),
                        result,
                    )
                    self.assertTrue(result["cleanup_errors"])
                    self.assertEqual(gg_lock._RECOVERY_CAPS, {})

    # --- Finding 2 (advisory): Windows-pin in-process RecursionError wrapped cleanly ---

    def test_windows_pin_overdeep_active_and_protocol_json_returns_anchored_worker_failed(self) -> None:
        # Carbon sec1 Finding 2: deeply nested JSON in .gg-recovery-active.json
        # or .gg-lock/protocol.json must return structured
        # blocked/indeterminate/anchored_worker_failed (matching POSIX) without
        # leaking RecursionError, releasing both the Directory pin and any held
        # recovery guard.
        with self.assertRaises(RecursionError):
            json.loads(_OVERDEEP_JSON)

        cases = (
            "overdeep_active_on_resume",
            "overdeep_protocol_on_new",
            "overdeep_protocol_on_resume_releases_guard",
        )
        for transport in self.transports:
            for case in cases:
                with self.subTest(
                    transport=transport, case=case,
                ), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp).resolve()
                    (root / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
                    pin_events: list[str] = []

                    with self._workspace_identities(transport, root):
                        if case == "overdeep_active_on_resume":
                            rid = str(uuid.uuid4())
                            (root / gg_lock.ACTIVE_NAME).write_bytes(_OVERDEEP_JSON)
                        elif case == "overdeep_protocol_on_new":
                            rid = None
                            lockdir = root / gg_lock.LOCK_DIR
                            lockdir.mkdir()
                            (lockdir / gg_lock.PROTOCOL_NAME).write_bytes(_OVERDEEP_JSON)
                        else:
                            rid = self._make_post_30_workspace(root)
                            (root / gg_lock.LOCK_DIR / gg_lock.PROTOCOL_NAME).write_bytes(_OVERDEEP_JSON)

                        before = snapshot(root)
                        result = self._anchored_call(
                            root, rid, transport, pin_events=pin_events,
                        )

                        self.assertEqual(
                            (result["status"], result["commit_state"], result["reason"]),
                            ("blocked", "indeterminate", "anchored_worker_failed"),
                            result,
                        )
                        self.assertEqual(result["recovery_id"], rid)
                        self.assertEqual(gg_lock._RECOVERY_CAPS, {})
                        if transport == "windows-pin":
                            self.assertEqual(pin_events, ["enter", "exit"])
                        self.assertEqual(snapshot(root), before)

    # --- Fix r1: foreign not_committed requires positive live-protocol evidence ---

    def _move_completed_foreign_record(self, base: Path, name: str) -> tuple[Path, Path, str]:
        source = base / f"{name}-source"
        target = base / f"{name}-target"
        source.mkdir()
        target.mkdir()
        (source / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
        (target / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
        completed = gg_lock.upgrade_offline(source, offline_confirmed=True)
        self.assertEqual(completed["status"], "completed", completed)
        rid = completed["recovery_id"]
        (source / gg_lock.LOCK_DIR).rename(target / gg_lock.LOCK_DIR)
        (target / gg_lock.RECOVERY_DIR).mkdir(exist_ok=True)
        (source / gg_lock.RECOVERY_DIR / rid).rename(target / gg_lock.RECOVERY_DIR / rid)
        return source, target, rid

    def test_same_workspace_post_30_contradictory_claim_and_missing_protocol_is_indeterminate(self) -> None:
        # Astra r1 Finding 1: on the same workspace after 30-completed.json,
        # if claim.json is tampered to another valid directory (with rechained
        # receipts) and .gg-lock/protocol.json is missing/corrupt (or .gg-lock
        # is absent), resume hits claim_mismatch and must close as
        # blocked/indeterminate while preserving evidence — never not_committed.
        proto_modes = ("protocol_missing", "protocol_corrupt", "lock_dir_missing")
        all_paths = (*self.transports, "none")
        for transport in all_paths:
            for proto_mode in proto_modes:
                with self.subTest(
                    transport=transport, proto_mode=proto_mode,
                ), tempfile.TemporaryDirectory() as tmp:
                    base = Path(tmp).resolve()
                    root = base / "ws"
                    other = base / "other"
                    root.mkdir()
                    other.mkdir()
                    with self._workspace_identities(transport, root, other):
                        rid = self._make_post_30_workspace(root)
                        rdir = root / gg_lock.RECOVERY_DIR / rid
                        claim_path = rdir / "claim.json"
                        claim = json.loads(claim_path.read_bytes())
                        claim["root_identity"] = gg_fs.identity(other, kind="directory")
                        claim_bytes = gg_fs.canonical_json_bytes(claim)
                        claim_path.write_bytes(claim_bytes)
                        rechain_receipts(rdir, gg_fs.sha256_bytes(claim_bytes))

                        lockdir = root / gg_lock.LOCK_DIR
                        proto_path = lockdir / gg_lock.PROTOCOL_NAME
                        if proto_mode == "protocol_missing":
                            proto_path.unlink()
                        elif proto_mode == "protocol_corrupt":
                            proto_path.write_bytes(b"{corrupt-protocol")
                        else:
                            lockdir.rename(base / "removed-lock")

                        before = snapshot(root)
                        try:
                            if transport == "none":
                                result = gg_lock.upgrade_offline(
                                    root, offline_confirmed=True, resume_id=rid,
                                )
                            else:
                                result = self._anchored_call(root, rid, transport)
                        finally:
                            _kill_recovery_caps()

                        self.assertEqual(
                            (result["status"], result["commit_state"], result["reason"]),
                            ("blocked", "indeterminate", "commit_state_unverifiable:claim_mismatch"),
                            result,
                        )
                        self.assertEqual(result["recovery_id"], rid)
                        self.assertEqual(gg_lock._RECOVERY_CAPS, {})
                        self.assertIn(str(rdir), result["preserved_paths"])
                        self.assertIn(str(root / gg_lock.ACTIVE_NAME), result["preserved_paths"])
                        self.assertEqual(snapshot(root), before)

    def test_commit_point_verified_foreign_requires_positive_evidence(self) -> None:
        # Foreign-record False (not_committed) requires positive evidence from
        # live .gg-lock/protocol.json matching both claim and 30-completed.json;
        # missing, corrupt, conflicting, or guard-damaged control closes as None.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()

            # 1. protocol.json missing -> None (indeterminate).
            with self.subTest(check="foreign_protocol_missing"):
                _source, target, rid = self._move_completed_foreign_record(base, "missing")
                rdir = target / gg_lock.RECOVERY_DIR / rid
                (target / gg_lock.LOCK_DIR / gg_lock.PROTOCOL_NAME).unlink()
                self.assertIsNone(gg_lock._commit_point_verified(target, rdir))

            # 2. protocol.json corrupt -> None (indeterminate).
            with self.subTest(check="foreign_protocol_corrupt"):
                _source, target, rid = self._move_completed_foreign_record(base, "corrupt")
                rdir = target / gg_lock.RECOVERY_DIR / rid
                (target / gg_lock.LOCK_DIR / gg_lock.PROTOCOL_NAME).write_bytes(b"{corrupt")
                self.assertIsNone(gg_lock._commit_point_verified(target, rdir))

            # 3. protocol.json names a third directory (neither target nor claim.root_identity) -> None.
            with self.subTest(check="foreign_protocol_third_root"):
                _source, target, rid = self._move_completed_foreign_record(base, "third")
                third = base / "third-dir"
                third.mkdir()
                rdir = target / gg_lock.RECOVERY_DIR / rid
                proto_path = target / gg_lock.LOCK_DIR / gg_lock.PROTOCOL_NAME
                proto = json.loads(proto_path.read_bytes())
                proto["root_identity"] = gg_fs.identity(third, kind="directory")
                proto_bytes = gg_fs.canonical_json_bytes(proto)
                proto_path.write_bytes(proto_bytes)
                new_proto_sha = gg_fs.sha256_bytes(proto_bytes)
                claim_sha = gg_fs.sha256_bytes((rdir / "claim.json").read_bytes())
                rechain_receipts(
                    rdir,
                    claim_sha,
                    {
                        "20-installed": {
                            "installed_protocol_sha256": new_proto_sha,
                            "current_protocol_sha256": new_proto_sha,
                        },
                        "30-completed": {
                            "installed_protocol_sha256": new_proto_sha,
                            "current_protocol_sha256": new_proto_sha,
                        },
                    },
                )
                self.assertIsNone(gg_lock._commit_point_verified(target, rdir))

            # 4. protocol.json recovery_id differs from receipt recovery_id -> None.
            with self.subTest(check="foreign_protocol_recovery_id_mismatch"):
                _source, target, rid = self._move_completed_foreign_record(base, "rid")
                rdir = target / gg_lock.RECOVERY_DIR / rid
                proto_path = target / gg_lock.LOCK_DIR / gg_lock.PROTOCOL_NAME
                proto = json.loads(proto_path.read_bytes())
                proto["recovery_id"] = str(uuid.uuid4())
                proto_bytes = gg_fs.canonical_json_bytes(proto)
                proto_path.write_bytes(proto_bytes)
                new_proto_sha = gg_fs.sha256_bytes(proto_bytes)
                claim_sha = gg_fs.sha256_bytes((rdir / "claim.json").read_bytes())
                rechain_receipts(
                    rdir,
                    claim_sha,
                    {
                        "20-installed": {
                            "installed_protocol_sha256": new_proto_sha,
                            "current_protocol_sha256": new_proto_sha,
                        },
                        "30-completed": {
                            "installed_protocol_sha256": new_proto_sha,
                            "current_protocol_sha256": new_proto_sha,
                        },
                    },
                )
                self.assertIsNone(gg_lock._commit_point_verified(target, rdir))

            # 5. protocol.json workspace_id differs from receipt current_workspace_id -> None.
            with self.subTest(check="foreign_protocol_workspace_id_mismatch"):
                _source, target, rid = self._move_completed_foreign_record(base, "wsid")
                rdir = target / gg_lock.RECOVERY_DIR / rid
                proto_path = target / gg_lock.LOCK_DIR / gg_lock.PROTOCOL_NAME
                proto = json.loads(proto_path.read_bytes())
                proto["workspace_id"] = str(uuid.uuid4())
                proto_bytes = gg_fs.canonical_json_bytes(proto)
                proto_path.write_bytes(proto_bytes)
                new_proto_sha = gg_fs.sha256_bytes(proto_bytes)
                claim_sha = gg_fs.sha256_bytes((rdir / "claim.json").read_bytes())
                rechain_receipts(
                    rdir,
                    claim_sha,
                    {
                        "20-installed": {
                            "installed_protocol_sha256": new_proto_sha,
                            "current_protocol_sha256": new_proto_sha,
                        },
                        "30-completed": {
                            "installed_protocol_sha256": new_proto_sha,
                            "current_protocol_sha256": new_proto_sha,
                        },
                    },
                )
                self.assertIsNone(gg_lock._commit_point_verified(target, rdir))

            # 6. protocol.json bytes do not match current_protocol_sha256 -> None.
            with self.subTest(check="foreign_protocol_sha256_bytes_mismatch"):
                _source, target, rid = self._move_completed_foreign_record(base, "bytes")
                rdir = target / gg_lock.RECOVERY_DIR / rid
                proto_path = target / gg_lock.LOCK_DIR / gg_lock.PROTOCOL_NAME
                proto = json.loads(proto_path.read_bytes())
                non_canonical = json.dumps(proto, indent=2).encode("utf-8")
                self.assertNotEqual(non_canonical, proto_path.read_bytes())
                proto_path.write_bytes(non_canonical)
                self.assertIsNone(gg_lock._commit_point_verified(target, rdir))

            # 7. Moved foreign .gg-lock with replaced guard (guard_replaced) -> None.
            with self.subTest(check="foreign_guard_replaced"):
                _source, target, rid = self._move_completed_foreign_record(base, "guard")
                rdir = target / gg_lock.RECOVERY_DIR / rid
                guard_path = target / gg_lock.LOCK_DIR / gg_lock.GUARD_NAME
                old_guard_id = gg_fs.identity(guard_path, kind="file")
                guard_path.rename(base / "old-foreign-guard-keep")
                guard_path.write_bytes(b"\x00")
                new_guard_id = gg_fs.identity(guard_path, kind="file")
                self.assertFalse(gg_fs.same_identity(old_guard_id, new_guard_id))
                self.assertIsNone(gg_lock._commit_point_verified(target, rdir))

            # 8. Positive control: intact copied foreign control + recovery
            #    (directory_identity_mismatch from relocation copy) -> False.
            with self.subTest(check="foreign_copied_relocation_is_not_committed"):
                source = base / "copy-source"
                target = base / "copy-target"
                source.mkdir()
                target.mkdir()
                (source / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
                (target / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
                completed = gg_lock.upgrade_offline(source, offline_confirmed=True)
                self.assertEqual(completed["status"], "completed", completed)
                rid = completed["recovery_id"]
                shutil.copytree(source / gg_lock.LOCK_DIR, target / gg_lock.LOCK_DIR)
                shutil.copytree(
                    source / gg_lock.RECOVERY_DIR / rid,
                    target / gg_lock.RECOVERY_DIR / rid,
                )
                inspected = gg_lock.inspect_lock(target)
                self.assertEqual(
                    (inspected["structure"], inspected["reason"]),
                    ("damaged", "directory_identity_mismatch"),
                    inspected,
                )
                self.assertTrue(inspected["relocation_candidate"])
                self.assertIs(
                    gg_lock._commit_point_verified(target, target / gg_lock.RECOVERY_DIR / rid),
                    False,
                )

    def test_identity_shape_unification_preserves_anchor_input_platform_restriction(self) -> None:
        # Advisory 1: unified _valid_identity_shape enforces shared JSON
        # identity rules (rejecting bool, negative device, zero inode; allowing
        # 64-bit Windows inodes) while _anchor_input_reason keeps its
        # current-platform restriction and exact rejection reasons.
        valid_win64 = {
            "platform": "win32",
            "kind": "directory",
            "device": 0,
            "inode": (1 << 63) - 1,
        }
        for platform in ("darwin", "linux", "win32"):
            ident = dict(valid_win64, platform=platform)
            self.assertTrue(gg_lock._valid_identity_shape(ident, "directory"))
            self.assertFalse(gg_lock._valid_identity_shape(ident, "file"))
        for bad in (
            None,
            {},
            dict(valid_win64, platform="freebsd"),
            dict(valid_win64, device=True),
            dict(valid_win64, device=False),
            dict(valid_win64, device=-1),
            dict(valid_win64, inode=True),
            dict(valid_win64, inode=0),
            dict(valid_win64, inode=-5),
        ):
            with self.subTest(bad=bad):
                self.assertFalse(gg_lock._valid_identity_shape(bad, "directory"))

        current = dict(valid_win64, platform=sys.platform)
        other_platform = "linux" if sys.platform != "linux" else "darwin"
        self.assertIsNone(gg_lock._anchor_input_reason(current, None))
        self.assertEqual(
            gg_lock._anchor_input_reason(dict(current, platform=other_platform), None),
            "target_changed",
        )
        self.assertEqual(
            gg_lock._anchor_input_reason(dict(current, inode=True), None),
            "target_changed",
        )
        self.assertEqual(
            gg_lock._anchor_input_reason(current, "not-a-uuid"),
            "recovery_id_invalid",
        )
        with patch.object(gg_lock, "sys", SimpleNamespace(platform="win32")):
            self.assertIsNone(gg_lock._anchor_input_reason(valid_win64, None))
            self.assertEqual(
                gg_lock._anchor_input_reason(dict(valid_win64, platform="darwin"), None),
                "target_changed",
            )
        with tempfile.TemporaryDirectory() as tmp:
            guard = Path(tmp) / "guard"
            guard.write_bytes(b"\x00")
            live_guard = gg_fs.identity(guard, kind="file")
            other_dev = live_guard["device"] + 1
            proto_good = {
                "schema": gg_lock.PROTOCOL_SCHEMA,
                "protocol": 2,
                "workspace_id": str(uuid.uuid4()),
                "root_identity": {"platform": "darwin", "kind": "directory", "device": other_dev, "inode": 10},
                "directory_identity": {"platform": "darwin", "kind": "directory", "device": other_dev, "inode": 11},
                "guard_identity": {"platform": "darwin", "kind": "file", "device": other_dev, "inode": 12},
            }
            live_root = {"platform": "darwin", "kind": "directory", "device": other_dev + 1, "inode": 20}
            live_dir = {"platform": "darwin", "kind": "directory", "device": other_dev + 1, "inode": 21}
            self.assertTrue(gg_lock._relocation_candidate(proto_good, live_root, live_dir, guard))
            proto_bad = dict(proto_good, root_identity=dict(proto_good["root_identity"], inode=True))
            self.assertFalse(gg_lock._relocation_candidate(proto_bad, live_root, live_dir, guard))

    # --- Fix r2: copied foreign control branch requires live non-empty regular guard ---

    @staticmethod
    def _snapshot_nofollow(root: Path) -> dict[Path, object]:
        entries: dict[Path, object] = {}
        for p in root.rglob("*"):
            rel = p.relative_to(root)
            if p.is_symlink():
                entries[rel] = ("symlink", os.readlink(p))
            elif p.is_dir():
                entries[rel] = None
            else:
                entries[rel] = p.read_bytes()
        return entries

    def _copy_completed_foreign_record(self, base: Path, name: str) -> tuple[Path, Path, str]:
        source = base / f"{name}-source"
        target = base / f"{name}-target"
        source.mkdir()
        target.mkdir()
        (source / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
        (target / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
        completed = gg_lock.upgrade_offline(source, offline_confirmed=True)
        self.assertEqual(completed["status"], "completed", completed)
        rid = completed["recovery_id"]
        shutil.copytree(source / gg_lock.LOCK_DIR, target / gg_lock.LOCK_DIR)
        shutil.copytree(
            source / gg_lock.RECOVERY_DIR / rid,
            target / gg_lock.RECOVERY_DIR / rid,
        )
        return source, target, rid

    @contextmanager
    def _apply_copied_guard_mode(self, base: Path, target: Path, guard_mode: str):
        guard_path = target / gg_lock.LOCK_DIR / gg_lock.GUARD_NAME
        if guard_mode == "intact":
            yield
            return
        if guard_mode == "missing":
            guard_path.unlink()
            yield
            return
        if guard_mode == "truncated":
            guard_path.write_bytes(b"")
            yield
            return
        if guard_mode == "directory":
            guard_path.unlink()
            guard_path.mkdir()
            yield
            return
        if guard_mode == "symlink":
            outside = base / f"outside-guard-{uuid.uuid4().hex}"
            outside.write_bytes(b"x")
            guard_path.unlink()
            try:
                os.symlink(outside, guard_path)
            except (OSError, NotImplementedError):
                real_lstat = os.lstat

                def fake_symlink_lstat(path, *args, **kwargs):
                    try:
                        same = Path(os.fsdecode(path)) == guard_path
                    except TypeError:
                        same = False
                    if same:
                        return SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_size=1)
                    return real_lstat(path, *args, **kwargs)

                with patch.object(os, "lstat", side_effect=fake_symlink_lstat):
                    yield
                return
            yield
            return
        if guard_mode == "lstat_error":
            real_lstat = os.lstat

            def fake_lstat_error(path, *args, **kwargs):
                try:
                    same = Path(os.fsdecode(path)) == guard_path
                except TypeError:
                    same = False
                if same:
                    raise PermissionError("simulated guard lstat denied")
                return real_lstat(path, *args, **kwargs)

            with patch.object(os, "lstat", side_effect=fake_lstat_error):
                yield
            return
        raise AssertionError(f"unexpected guard_mode: {guard_mode}")

    def test_copied_foreign_control_requires_live_nonempty_regular_guard(self) -> None:
        # Astra r2 Finding 1 / Carbon r3 Advisory 1: in the copied-control
        # (directory_identity_mismatch) branch, matching JSON identities alone
        # must not return False (not_committed); the live .gg-lock/guard must
        # be a non-empty regular file checked via lstat (no symlink following,
        # no original inode match required).
        cases = (
            ("intact", False, True),
            ("missing", None, False),
            ("truncated", None, False),
            ("symlink", None, False),
            ("directory", None, False),
            ("lstat_error", None, False),
        )
        for guard_mode, expected_verified, expected_reloc in cases:
            with self.subTest(guard_mode=guard_mode), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                _source, target, rid = self._copy_completed_foreign_record(base, guard_mode)
                rdir = target / gg_lock.RECOVERY_DIR / rid
                guard_path = target / gg_lock.LOCK_DIR / gg_lock.GUARD_NAME
                proto = json.loads((target / gg_lock.LOCK_DIR / gg_lock.PROTOCOL_NAME).read_bytes())

                if guard_mode == "intact":
                    # Copied guard has a new inode; original inode match is not required.
                    copied_guard_id = gg_fs.identity(guard_path, kind="file")
                    self.assertFalse(
                        gg_fs.same_identity(copied_guard_id, proto["guard_identity"]),
                    )

                with self._apply_copied_guard_mode(base, target, guard_mode):
                    inspected = gg_lock.inspect_lock(target)
                    self.assertEqual(
                        (inspected["structure"], inspected["reason"]),
                        ("damaged", "directory_identity_mismatch"),
                        inspected,
                    )
                    self.assertIs(inspected["relocation_candidate"], expected_reloc)
                    self.assertIs(gg_lock._commit_point_verified(target, rdir), expected_verified)

                    if guard_mode == "intact":
                        # Active marker suppresses the relocation diagnostic flag while
                        # intact copied control still verifies as False (not_committed).
                        (target / gg_lock.ACTIVE_NAME).write_bytes(b"{corrupt-active")
                        inspected_active = gg_lock.inspect_lock(target)
                        self.assertEqual(
                            (inspected_active["structure"], inspected_active["reason"]),
                            ("damaged", "directory_identity_mismatch"),
                            inspected_active,
                        )
                        self.assertFalse(inspected_active["relocation_candidate"])
                        self.assertIs(gg_lock._commit_point_verified(target, rdir), False)

    def test_copied_foreign_guard_damage_in_public_resume_is_indeterminate(self) -> None:
        # Side-by-side on the same copied fixture through public/anchored resume
        # error paths: intact copied guard closes as blocked/not_committed while
        # missing, truncated (0-byte), or symlink guard closes as
        # blocked/indeterminate with all evidence untouched.
        guard_modes = ("intact", "missing", "truncated", "symlink")
        all_paths = (*self.transports, "none")

        # 1. Target holds its own active marker (recovery_id_mismatch) across
        #    all transports plus public upgrade_offline (none).
        for transport in all_paths:
            for guard_mode in guard_modes:
                with self.subTest(
                    scenario="other_active", transport=transport, guard_mode=guard_mode,
                ), tempfile.TemporaryDirectory() as tmp:
                    base = Path(tmp).resolve()
                    source = base / "source"
                    target = base / "target"
                    source.mkdir()
                    target.mkdir()
                    (source / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
                    (target / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
                    with self._workspace_identities(transport, source, target):
                        completed = gg_lock.upgrade_offline(source, offline_confirmed=True)
                        self.assertEqual(completed["status"], "completed", completed)
                        rid_foreign = completed["recovery_id"]

                        rid_target = self._interrupted_at_active(target)
                        self.assertNotEqual(rid_target, rid_foreign)

                        shutil.copytree(source / gg_lock.LOCK_DIR, target / gg_lock.LOCK_DIR)
                        shutil.copytree(
                            source / gg_lock.RECOVERY_DIR / rid_foreign,
                            target / gg_lock.RECOVERY_DIR / rid_foreign,
                        )
                        rdir = target / gg_lock.RECOVERY_DIR / rid_foreign
                        proto = json.loads(
                            (target / gg_lock.LOCK_DIR / gg_lock.PROTOCOL_NAME).read_bytes()
                        )
                        if guard_mode == "intact":
                            copied_guard_id = gg_fs.identity(
                                target / gg_lock.LOCK_DIR / gg_lock.GUARD_NAME, kind="file",
                            )
                            self.assertFalse(
                                gg_fs.same_identity(copied_guard_id, proto["guard_identity"]),
                            )

                        with self._apply_copied_guard_mode(base, target, guard_mode):
                            inspected = gg_lock.inspect_lock(target)
                            self.assertEqual(
                                (inspected["structure"], inspected["reason"]),
                                ("damaged", "directory_identity_mismatch"),
                                inspected,
                            )
                            # Active marker suppresses the relocation diagnostic flag.
                            self.assertFalse(inspected["relocation_candidate"])

                            before = self._snapshot_nofollow(target)
                            try:
                                if transport == "none":
                                    result = gg_lock.upgrade_offline(
                                        target, offline_confirmed=True, resume_id=rid_foreign,
                                    )
                                else:
                                    result = self._anchored_call(target, rid_foreign, transport)
                            finally:
                                _kill_recovery_caps()

                            expected_triple = (
                                ("blocked", "not_committed", "recovery_id_mismatch")
                                if guard_mode == "intact"
                                else (
                                    "blocked",
                                    "indeterminate",
                                    "commit_state_unverifiable:recovery_id_mismatch",
                                )
                            )
                            self.assertEqual(
                                (result["status"], result["commit_state"], result["reason"]),
                                expected_triple,
                                result,
                            )
                            self.assertEqual(result["recovery_id"], rid_foreign)
                            self.assertEqual(gg_lock._RECOVERY_CAPS, {})
                            self.assertIn(str(rdir), result["preserved_paths"])
                            self.assertIn(str(target / gg_lock.ACTIVE_NAME), result["preserved_paths"])
                            self.assertEqual(self._snapshot_nofollow(target), before)

        # 2. Copied post-30 workspace (with matching foreign active marker) in
        #    public upgrade_offline hits recovery_guard_mismatch and routes
        #    through _commit_point_verified's copy branch.
        for guard_mode in guard_modes:
            with self.subTest(
                scenario="copied_post_30_active", transport="none", guard_mode=guard_mode,
            ), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                source = base / "source"
                target = base / "target"
                source.mkdir()
                target.mkdir()
                (target / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
                rid_foreign = self._make_post_30_workspace(source)

                shutil.copytree(source / gg_lock.LOCK_DIR, target / gg_lock.LOCK_DIR)
                shutil.copytree(source / gg_lock.RECOVERY_DIR, target / gg_lock.RECOVERY_DIR)
                shutil.copy2(source / gg_lock.ACTIVE_NAME, target / gg_lock.ACTIVE_NAME)
                rdir = target / gg_lock.RECOVERY_DIR / rid_foreign

                with self._apply_copied_guard_mode(base, target, guard_mode):
                    inspected = gg_lock.inspect_lock(target)
                    self.assertEqual(
                        (inspected["structure"], inspected["reason"]),
                        ("damaged", "directory_identity_mismatch"),
                        inspected,
                    )
                    self.assertFalse(inspected["relocation_candidate"])

                    before = self._snapshot_nofollow(target)
                    try:
                        result = gg_lock.upgrade_offline(
                            target, offline_confirmed=True, resume_id=rid_foreign,
                        )
                    finally:
                        _kill_recovery_caps()

                    expected_triple = (
                        ("blocked", "not_committed", "recovery_guard_mismatch")
                        if guard_mode == "intact"
                        else (
                            "blocked",
                            "indeterminate",
                            "commit_state_unverifiable:recovery_guard_mismatch",
                        )
                    )
                    self.assertEqual(
                        (result["status"], result["commit_state"], result["reason"]),
                        expected_triple,
                        result,
                    )
                    self.assertEqual(result["recovery_id"], rid_foreign)
                    self.assertEqual(gg_lock._RECOVERY_CAPS, {})
                    self.assertIn(str(rdir), result["preserved_paths"])
                    self.assertIn(str(target / gg_lock.ACTIVE_NAME), result["preserved_paths"])
                    self.assertEqual(self._snapshot_nofollow(target), before)


if __name__ == "__main__":
    unittest.main()
