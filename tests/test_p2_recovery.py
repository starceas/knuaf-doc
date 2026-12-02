"""P2 lane B tests — recovery claim/stages/resume (SPEC §5.1, API §3).

Covers P2-L08-recovery/race and the B-owned parts of P2-P16 lineage:
dispositions, hash chain integrity, commit-point 0/2/3/4 semantics,
exclusive resume, tamper detection, original-lock preservation and
normal-write blocking while an active recovery exists.

Lane-local band tests; no product PASS or platform support claims.
"""
import json
import os
import shutil
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from tests._harness import ContractCase, runtime

gg_fs = runtime("gg_fs")
gg_lock = runtime("gg_lock")

STAGES = ("00-prepared", "10-quarantined", "20-installed",
          "30-completed")


class _LyingStr(str):
    """A ``str`` subclass that claims to equal any canonical id.

    ``isinstance(value, str)`` accepts it, and the round-trip test asks
    the subclass whether the canonical spelling equals it -- which it
    answers with True although its own characters are a braced id that
    would become a different path component. Only an exact type test
    refuses it.
    """

    __hash__ = str.__hash__

    def __eq__(self, other):
        # Lie only to a plain str: ``uuid.UUID`` itself counts its None
        # arguments with ``==``, so an always-True answer would make the
        # parser refuse the value and hide a loosened type test.
        if type(other) is str:
            return True
        return str.__eq__(self, other)

    def __ne__(self, other):
        result = self.__eq__(other)
        return result if result is NotImplemented else not result


def _boom(stage):
    def hit(name):
        if name == stage:
            raise RuntimeError("fault:" + stage)
    return hit


def _kill_recovery_caps():
    """Simulate process death: close every held recovery fd so the OS
    locks drop, then forget the capabilities."""
    for cap in list(gg_lock._RECOVERY_CAPS.values()):
        for fd in (cap._fd, cap._new_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        cap._fd = cap._new_fd = None
        cap.released = True
    gg_lock._RECOVERY_CAPS.clear()


class RecoveryCase(ContractCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="p2b-rec-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        gg_lock._FAULT = None

    def tearDown(self):
        gg_lock._FAULT = None
        _kill_recovery_caps()

    # -------------------------------------------------------- helpers

    def _project(self, payload='{"schema_version":2, "revision": 0}'):
        (self.root / "project.json").write_text(payload)
        return payload.encode()

    def _replace_guard(self):
        guard = self.root / ".gg-lock" / "guard"
        old_guard_id = gg_fs.identity(guard, kind="file")
        replacement = guard.with_name("guard-replacement")
        # Keep the old inode allocated until its replacement exists.
        # Unlink + recreate can reuse the inode, leaving a ready lock.
        replacement.write_bytes(b"X")
        os.replace(replacement, guard)
        self.assertFalse(gg_fs.same_identity(
            old_guard_id, gg_fs.identity(guard, kind="file")))
        status = gg_lock.inspect_lock(self.root)
        self.assertEqual(status["structure"], "damaged")
        self.assertEqual(status["reason"], "guard_replaced")

    def _rdir(self, rid):
        return self.root / ".gg-recovery" / rid

    def _read_receipt(self, rid, stage):
        return json.loads(
            (self._rdir(rid) / (stage + ".json")).read_bytes())

    def _chain(self, rid):
        out = {}
        for stage in STAGES:
            path = self._rdir(rid) / (stage + ".json")
            if path.exists():
                data = path.read_bytes()
                out[stage] = (json.loads(data), gg_fs.sha256_bytes(data))
        return out

    def _assert_valid_chain(self, rid):
        receipts = self._chain(rid)
        self.assertEqual(set(receipts), set(STAGES))
        prev = None
        for stage in STAGES:
            receipt, _sha = receipts[stage]
            self.assertEqual(receipt["schema"],
                             "gg-lock-recovery-stage/1")
            self.assertEqual(receipt["stage"], stage)
            self.assertEqual(receipt["recovery_id"], rid)
            self.assertEqual(receipt["previous_sha256"], prev)
            prev = receipt and receipts[stage][1]
        return receipts

    def _protocol_sha(self):
        return gg_fs.sha256_bytes(
            (self.root / ".gg-lock" / "protocol.json").read_bytes())

    # ---------------------------------------------------------- tests

    def test_legacy_full_recovery(self):
        original = self._project()
        result = gg_lock.upgrade_offline(self.root, offline_confirmed=True)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["commit_state"], "committed")
        rid = result["recovery_id"]
        receipts = self._assert_valid_chain(rid)
        claim = json.loads((self._rdir(rid) / "claim.json").read_bytes())
        self.assertEqual(claim["schema"], "gg-lock-recovery-claim/1")
        self.assertEqual(claim["disposition"], "legacy_or_unknown")
        self.assertIsNone(claim["previous_workspace_id"])
        self.assertEqual(
            claim["canonical_sha256"], gg_fs.sha256_bytes(original))
        self.assertEqual(claim["original_lock"]["structure"], "absent")
        # Canonical preserved byte-for-byte; active cleaned; new v2
        # control usable.
        self.assertEqual((self.root / "project.json").read_bytes(),
                         original)
        self.assertFalse(
            (self.root / ".gg-recovery-active.json").exists())
        with gg_lock.Lock(self.root):
            pass
        # Completion re-query is read-only.
        again = gg_lock.upgrade_offline(
            self.root, offline_confirmed=True, resume_id=rid)
        self.assertEqual(again["status"], "already_completed")
        self.assertEqual(again["commit_state"], "committed")

    def test_offline_flag_required(self):
        self._project()
        result = gg_lock.upgrade_offline(self.root, offline_confirmed=False)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["commit_state"], "not_committed")
        self.assertEqual(result["reason"], "offline_confirmation_required")
        self.assertFalse((self.root / ".gg-recovery").exists())

    def test_ready_and_empty_refused(self):
        gg_lock.install_new(self.root)
        (self.root / "project.json").write_text("{}")
        result = gg_lock.upgrade_offline(self.root, offline_confirmed=True)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["commit_state"], "not_committed")
        self.assertEqual(result["reason"], "already_installed")
        empty = Path(self.tmp.name) / "empty"
        empty.mkdir()
        result = gg_lock.upgrade_offline(empty, offline_confirmed=True)
        self.assertEqual(result["commit_state"], "not_committed")
        self.assertEqual(result["reason"], "nothing_to_recover")

    def test_same_workspace_repair_preserves_identity(self):
        proto = gg_lock.install_new(self.root)
        ws = proto["workspace_id"]
        old_dir_id = gg_fs.identity(self.root / ".gg-lock",
                                    kind="directory")
        self._project()
        # Damage: replace the guard.
        self._replace_guard()
        result = gg_lock.upgrade_offline(self.root, offline_confirmed=True)
        self.assertEqual(result["status"], "completed")
        rid = result["recovery_id"]
        claim = json.loads((self._rdir(rid) / "claim.json").read_bytes())
        self.assertEqual(claim["disposition"], "same_workspace_repair")
        self.assertEqual(claim["previous_workspace_id"], ws)
        # Original control preserved with identical identity.
        preserved = self._rdir(rid) / "original-lock"
        self.assertTrue(gg_fs.same_identity(
            gg_fs.identity(preserved, kind="directory"), old_dir_id))
        self.assertTrue((preserved / "protocol.json").exists())
        # workspace_id survives; recovery_id recorded in new protocol.
        st = gg_lock.inspect_lock(self.root)
        self.assertEqual(st["protocol"]["workspace_id"], ws)
        self.assertEqual(st["protocol"]["recovery_id"], rid)
        # Lineage trusted for the same-workspace chain.
        prev_sha = gg_fs.sha256_bytes(
            (preserved / "protocol.json").read_bytes())
        res = gg_lock.verify_recovery_lineage(
            self.root,
            previous_workspace_id=ws,
            previous_protocol_sha256=prev_sha,
            current_workspace_id=ws,
            current_protocol_sha256=self._protocol_sha())
        self.assertTrue(res["trusted"], res)
        self.assertEqual(res["recovery_ids"], [rid])

    def test_copied_workspace_recovery(self):
        base = Path(self.tmp.name) / "base"
        base.mkdir()
        proto = gg_lock.install_new(base)
        (base / "project.json").write_text("{}")
        copy = Path(self.tmp.name) / "copy"
        shutil.copytree(base, copy)
        result = gg_lock.upgrade_offline(copy, offline_confirmed=True)
        self.assertEqual(result["status"], "completed")
        claim = json.loads(
            (copy / ".gg-recovery" / result["recovery_id"]
             / "claim.json").read_bytes())
        self.assertEqual(claim["disposition"], "copied_workspace")
        self.assertEqual(claim["previous_workspace_id"],
                         proto["workspace_id"])
        st = gg_lock.inspect_lock(copy)
        self.assertNotEqual(st["protocol"]["workspace_id"],
                            proto["workspace_id"])
        # A copied-workspace chain never re-trusts old publications.
        res = gg_lock.verify_recovery_lineage(
            copy,
            previous_workspace_id=proto["workspace_id"],
            previous_protocol_sha256=claim["previous_protocol_sha256"],
            current_workspace_id=st["protocol"]["workspace_id"],
            current_protocol_sha256=gg_fs.sha256_bytes(
                (copy / ".gg-lock" / "protocol.json").read_bytes()))
        self.assertFalse(res["trusted"])
        self.assertTrue(res["reason"].startswith("disposition_untrusted"))

    def test_active_blocks_new_recovery_and_writes(self):
        self._project()
        (self.root / ".gg-recovery-active.json").write_text(
            '{"schema":"gg-lock-recovery-claim/1","recovery_id":"x"}')
        result = gg_lock.upgrade_offline(self.root, offline_confirmed=True)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["commit_state"], "not_committed")
        # Corrupt active also fails closed.
        (self.root / ".gg-recovery-active.json").write_bytes(b"junk")
        result = gg_lock.upgrade_offline(self.root, offline_confirmed=True)
        self.assertEqual(result["commit_state"], "not_committed")

    def test_crash_before_any_stage_is_orphan_evidence(self):
        self._project()
        gg_lock._FAULT = _boom("after_active")
        with self.assertRaises(RuntimeError):
            gg_lock.upgrade_offline(self.root, offline_confirmed=True)
        _kill_recovery_caps()
        # Active published, no stage receipts: product unchanged.
        self.assertTrue(
            (self.root / ".gg-recovery-active.json").exists())
        self.assertTrue((self.root / "project.json").exists())
        rid = json.loads(
            (self.root / ".gg-recovery-active.json").read_bytes()
        )["recovery_id"]
        result = gg_lock.upgrade_offline(
            self.root, offline_confirmed=True, resume_id=rid)
        self.assertEqual(result["status"], "completed")
        self._assert_valid_chain(rid)

    def test_crash_after_quarantine_resume(self):
        gg_lock.install_new(self.root)
        self._project()
        # Damaged guard: recovery is needed and quarantine applies.
        self._replace_guard()
        gg_lock._FAULT = _boom("after_quarantine")
        with self.assertRaises(RuntimeError):
            gg_lock.upgrade_offline(self.root, offline_confirmed=True)
        _kill_recovery_caps()
        rid = json.loads(
            (self.root / ".gg-recovery-active.json").read_bytes()
        )["recovery_id"]
        # Physical quarantine done, 10 receipt may exist or not; resume
        # must reach a complete chain either way.
        result = gg_lock.upgrade_offline(
            self.root, offline_confirmed=True, resume_id=rid)
        self.assertEqual(result["status"], "completed")
        self._assert_valid_chain(rid)
        self.assertTrue(
            (self._rdir(rid) / "original-lock" / "protocol.json")
            .exists())

    def test_crash_after_install_resume(self):
        self._project()
        gg_lock._FAULT = _boom("after_install")
        with self.assertRaises(RuntimeError):
            gg_lock.upgrade_offline(self.root, offline_confirmed=True)
        _kill_recovery_caps()
        rid = json.loads(
            (self.root / ".gg-recovery-active.json").read_bytes()
        )["recovery_id"]
        result = gg_lock.upgrade_offline(
            self.root, offline_confirmed=True, resume_id=rid)
        self.assertEqual(result["status"], "completed")
        self._assert_valid_chain(rid)
        st = gg_lock.inspect_lock(self.root)
        self.assertEqual(st["structure"], "ready")

    def test_crash_after_completed_cleanup_only(self):
        self._project()
        gg_lock._FAULT = _boom("after_30-completed")
        with self.assertRaises(RuntimeError):
            gg_lock.upgrade_offline(self.root, offline_confirmed=True)
        _kill_recovery_caps()
        rid = json.loads(
            (self.root / ".gg-recovery-active.json").read_bytes()
        )["recovery_id"]
        result = gg_lock.upgrade_offline(
            self.root, offline_confirmed=True, resume_id=rid)
        self.assertEqual(result["status"], "completed")
        self.assertFalse(
            (self.root / ".gg-recovery-active.json").exists())
        with gg_lock.Lock(self.root):
            pass

    def _tree(self, base):
        out = set()
        for dirpath, _dirnames, filenames in os.walk(str(base)):
            rel = os.path.relpath(dirpath, str(base))
            out.add(("d", rel))
            for name in filenames:
                out.add(("f", os.path.join(rel, name)))
        return out

    def test_resume_id_shape_refused_before_any_touch(self):
        self._project()
        outside_tmp = tempfile.TemporaryDirectory(prefix="p2b-out-")
        self.addCleanup(outside_tmp.cleanup)
        outside = Path(outside_tmp.name)
        (outside / "keep.txt").write_text("keep", encoding="utf-8")
        outside_tree = self._tree(outside)
        rid = "3f2b9c1e-5d4a-4b8e-9c7f-0a1b2c3d4e5f"
        bad = [
            # path escapes: relative and absolute, both platforms' forms
            "../x",
            "../../outside/x",
            str(outside),
            "/tmp/gg-resume-escape",
            "C:\\x",
            "C:x",
            "\\x",
            "\\\\server\\share\\x",
            # UUID-shaped but not canonical
            rid.upper(),
            "{" + rid + "}",
            rid.replace("-", ""),
            "urn:uuid:" + rid,
            # canonical characters with decoration that must not pass
            " " + rid,
            rid + " ",
            "\n" + rid,
            rid + "\n",
            rid.replace("3", "\uff13"),
            rid.replace("3", "\u0663"),
            rid.replace("-", "\uff0d"),
            rid + "\x00",
            # empty / blank
            "",
            " ",
            # non-strings
            123,
            b"3f2b9c1e-5d4a-4b8e-9c7f-0a1b2c3d4e5f",
            ["x"],
            {"id": rid},
            uuid.UUID(rid),
            # a str subclass that reads as canonical while its own
            # characters are a non-canonical spelling of the same id
            _LyingStr("{" + rid + "}"),
        ]
        # The refusal has to happen before the folder is inspected or any
        # recovery helper runs: the patched stand-ins are never called, so
        # moving the shape test behind identity() turns this red.
        with patch.object(gg_lock.gg_fs, "identity") as identity, \
                patch.object(gg_lock, "_recovery_resume") as resume, \
                patch.object(gg_lock, "_recovery_new") as new:
            for value in bad:
                with self.subTest(resume_id=str(value)):
                    before = self._tree(self.root)
                    result = gg_lock.upgrade_offline(
                        self.root, offline_confirmed=True, resume_id=value)
                    self.assertEqual(result["status"], "blocked")
                    self.assertEqual(result["commit_state"], "not_committed")
                    self.assertEqual(result["reason"], "recovery_id_invalid")
                    self.assertEqual(result["recovery_id"], value)
                    self.assertEqual(self._tree(self.root), before)
                    self.assertFalse((self.root / ".gg-recovery").exists())
                    self.assertEqual(self._tree(outside), outside_tree)
            # Shape is checked before the folder is inspected, so the
            # reason never depends on whether recovery could have started.
            empty = Path(self.tmp.name) / "empty"
            empty.mkdir()
            result = gg_lock.upgrade_offline(
                empty, offline_confirmed=True, resume_id="../x")
            self.assertEqual(result["reason"], "recovery_id_invalid")
            self.assertFalse((empty / ".gg-recovery").exists())
            identity.assert_not_called()
            resume.assert_not_called()
            new.assert_not_called()
        # ... and before the offline confirmation requirement? No: the
        # confirmation gate keeps its own reason, shape only wins when
        # the call was otherwise allowed to touch the folder.
        result = gg_lock.upgrade_offline(
            self.root, offline_confirmed=False, resume_id="../x")
        self.assertEqual(result["reason"], "offline_confirmation_required")

    def test_resume_id_shape_accepts_canonical_only(self):
        self._project()
        result = gg_lock.upgrade_offline(self.root, offline_confirmed=True)
        self.assertEqual(result["status"], "completed")
        rid = result["recovery_id"]
        # The id the recovery minted is already canonical, so resuming it
        # is the documented continue path.
        self.assertEqual(str(uuid.UUID(rid)), rid)
        # Every non-canonical spelling of a UUID is refused, whatever the
        # recovery state; a fixed value keeps the case independent of
        # which hex digits the random id happened to draw.
        other = "3f2b9c1e-5d4a-4b8e-9c7f-0a1b2c3d4e5f"
        for variant in (other.upper(), "{" + other + "}",
                        other.replace("-", ""), "urn:uuid:" + other):
            with self.subTest(variant=variant):
                again = gg_lock.upgrade_offline(
                    self.root, offline_confirmed=True, resume_id=variant)
                self.assertEqual(again["status"], "blocked")
                self.assertEqual(again["reason"], "recovery_id_invalid")
        again = gg_lock.upgrade_offline(
            self.root, offline_confirmed=True, resume_id=rid)
        self.assertEqual(again["status"], "already_completed")
        self.assertEqual(again["commit_state"], "committed")
        self.assertEqual(again["recovery_id"], rid)

    def test_wrong_resume_id_and_busy_guard(self):
        self._project()
        gg_lock._FAULT = _boom("after_active")
        with self.assertRaises(RuntimeError):
            gg_lock.upgrade_offline(self.root, offline_confirmed=True)
        _kill_recovery_caps()
        rid = json.loads(
            (self.root / ".gg-recovery-active.json").read_bytes()
        )["recovery_id"]
        result = gg_lock.upgrade_offline(
            self.root, offline_confirmed=True,
            resume_id=str(uuid.UUID(int=uuid.UUID(rid).int ^ 1)))
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "recovery_id_mismatch")
        # A held recovery guard means only one resume proceeds.
        port = gg_lock._PORT
        fd = port.open_guard(self._rdir(rid) / "guard")
        port.lock(fd)
        try:
            result = gg_lock.upgrade_offline(
                self.root, offline_confirmed=True, resume_id=rid)
            self.assertEqual(result["status"], "blocked")
            self.assertTrue(result["reason"].startswith("recovery_guard"))
        finally:
            port.unlock(fd)
            os.close(fd)
        # After release, resume proceeds.
        result = gg_lock.upgrade_offline(
            self.root, offline_confirmed=True, resume_id=rid)
        self.assertEqual(result["status"], "completed")

    def test_stage_tamper_blocked(self):
        self._project()
        gg_lock._FAULT = _boom("after_20-installed")
        with self.assertRaises(RuntimeError):
            gg_lock.upgrade_offline(self.root, offline_confirmed=True)
        _kill_recovery_caps()
        rid = json.loads(
            (self.root / ".gg-recovery-active.json").read_bytes()
        )["recovery_id"]
        receipt = self._rdir(rid) / "00-prepared.json"
        data = json.loads(receipt.read_bytes())
        data["canonical_sha256"] = "0" * 64
        receipt.write_bytes(gg_fs.canonical_json_bytes(data))
        result = gg_lock.upgrade_offline(
            self.root, offline_confirmed=True, resume_id=rid)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["commit_state"], "not_committed")
        self.assertTrue(
            result["reason"].startswith("stage_field_mismatch"))

    def test_commit_then_indeterminate_when_control_lost(self):
        self._project()
        gg_lock._FAULT = _boom("after_30-completed")
        with self.assertRaises(RuntimeError):
            gg_lock.upgrade_offline(self.root, offline_confirmed=True)
        _kill_recovery_caps()
        rid = json.loads(
            (self.root / ".gg-recovery-active.json").read_bytes()
        )["recovery_id"]
        # Commit happened (30 receipt + new control), then the control
        # vanished: post-commit state cannot be verified.
        shutil.rmtree(self.root / ".gg-lock")
        result = gg_lock.upgrade_offline(
            self.root, offline_confirmed=True, resume_id=rid)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["commit_state"], "indeterminate")

    def test_committed_cleanup_pending(self):
        self._project()
        original_unlink = os.unlink
        calls = {"failed": False}

        def flaky(path, *a, **k):
            if str(path).endswith(".gg-recovery-active.json") and not \
                    calls["failed"]:
                calls["failed"] = True
                raise OSError("simulated unlink failure")
            return original_unlink(path, *a, **k)

        os.unlink = flaky
        try:
            result = gg_lock.upgrade_offline(
                self.root, offline_confirmed=True)
        finally:
            os.unlink = original_unlink
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["commit_state"],
                         "committed_cleanup_pending")
        self.assertTrue(result["cleanup_errors"])

    def test_writes_blocked_during_active(self):
        self._project()
        # Legacy pre-v2 lock dir so recovery applies.
        (self.root / ".gg-lock").mkdir()
        (self.root / ".gg-lock" / "owner.json").write_text("{}")
        # Crash after the new control is installed: valid v2 lock AND
        # an active recovery coexist; writes must still be refused.
        gg_lock._FAULT = _boom("after_install")
        with self.assertRaises(RuntimeError):
            gg_lock.upgrade_offline(self.root, offline_confirmed=True)
        _kill_recovery_caps()
        self.assertEqual(gg_lock.inspect_lock(self.root)["structure"],
                         "ready")
        with self.assertRaises(gg_lock.LockError) as cm:
            gg_lock.Lock(self.root).__enter__()
        self.assertEqual(cm.exception.reason, "recovery_active")

    def test_recovery_capability_not_for_product(self):
        captured = {}
        original = gg_lock._verify_installed_control

        def spy(root, rec_cap):
            captured["cap"] = rec_cap
            return original(root, rec_cap)

        self._project()
        gg_lock._verify_installed_control = spy
        try:
            gg_lock.upgrade_offline(self.root, offline_confirmed=True)
        finally:
            gg_lock._verify_installed_control = original
        cap = captured["cap"]
        with self.assertRaises(gg_lock.LockError):
            gg_lock.assert_held(cap, self.root)

    def test_lineage_wrong_endpoints_and_broken_chain(self):
        proto = gg_lock.install_new(self.root)
        ws = proto["workspace_id"]
        self._project()
        self._replace_guard()
        result = gg_lock.upgrade_offline(self.root, offline_confirmed=True)
        self.assertEqual(result["status"], "completed", result)
        rid = result["recovery_id"]
        res = gg_lock.verify_recovery_lineage(
            self.root, previous_workspace_id="bogus",
            previous_protocol_sha256="0" * 64,
            current_workspace_id=ws,
            current_protocol_sha256=self._protocol_sha())
        self.assertFalse(res["trusted"])
        self.assertEqual(res["reason"], "chain_missing")
        # Break the chain: remove a stage.
        os.unlink(self._rdir(rid) / "10-quarantined.json")
        res = gg_lock.verify_recovery_lineage(
            self.root,
            previous_workspace_id=ws,
            previous_protocol_sha256="x" * 64,
            current_workspace_id=ws,
            current_protocol_sha256=self._protocol_sha())
        self.assertFalse(res["trusted"])
        self.assertEqual(res["reason"], "chain_missing")

    def test_post_commit_io_error_verifies_commit_point_new_and_resume(self):
        # I-01: OSError/FsError after 30-completed.json must verify the
        # commit point rather than reporting not_committed, and must
        # report indeterminate when verification itself is blocked.
        for exc_label, exc_factory in (
            ("os_error", lambda: OSError("simulated post-commit io")),
            ("fs_error", lambda: gg_fs.FsError("simulated_fs_io")),
        ):
            for mode in ("new", "resume"):
                for verify_mode in ("verifiable", "receipt_unreadable", "inspect_blocked"):
                    with self.subTest(exc=exc_label, mode=mode, verify=verify_mode):
                        sub = Path(self.tmp.name) / f"i01-{exc_label}-{mode}-{verify_mode}"
                        sub.mkdir()
                        (sub / "project.json").write_text('{"schema_version":2,"revision":0}')
                        resume_id = None
                        if mode == "resume":
                            with patch.object(gg_lock, "_FAULT", _boom("after_active")):
                                with self.assertRaises(RuntimeError):
                                    gg_lock.upgrade_offline(sub, offline_confirmed=True)
                            resume_id = json.loads(
                                (sub / gg_lock.ACTIVE_NAME).read_bytes()
                            )["recovery_id"]

                        orig_read_bytes = gg_fs.read_bytes
                        orig_inspect = gg_lock._inspect
                        fault_fired = {"value": False}

                        def fire_after_30(stage):
                            if stage == "after_30-completed":
                                fault_fired["value"] = True
                                raise exc_factory()

                        def blocked_read_bytes(path):
                            if fault_fired["value"] and Path(path).name == "30-completed.json":
                                raise PermissionError("cannot read 30-completed")
                            return orig_read_bytes(path)

                        def blocked_inspect(root):
                            if fault_fired["value"]:
                                raise gg_fs.FsError("inspect_denied")
                            return orig_inspect(root)

                        with patch.object(gg_lock, "_FAULT", fire_after_30):
                            if verify_mode == "receipt_unreadable":
                                ctx = patch.object(gg_fs, "read_bytes", side_effect=blocked_read_bytes)
                            elif verify_mode == "inspect_blocked":
                                ctx = patch.object(gg_lock, "_inspect", side_effect=blocked_inspect)
                            else:
                                ctx = patch.object(gg_lock, "_inspect", side_effect=orig_inspect)
                            with ctx:
                                result = gg_lock.upgrade_offline(
                                    sub, offline_confirmed=True, resume_id=resume_id
                                )

                        self.assertEqual(result["status"], "blocked", result)
                        self.assertEqual(gg_lock._RECOVERY_CAPS, {})
                        rid = result["recovery_id"]
                        self.assertTrue((sub / ".gg-recovery" / rid / "30-completed.json").exists())
                        self.assertTrue((sub / gg_lock.ACTIVE_NAME).exists())
                        if verify_mode == "verifiable":
                            self.assertEqual(result["commit_state"], "committed_cleanup_pending", result)
                        else:
                            self.assertEqual(result["commit_state"], "indeterminate", result)
                            self.assertTrue(
                                result["reason"].startswith("commit_state_unverifiable:"),
                                result,
                            )
                        # Without restarting or calling _kill_recovery_caps(),
                        # resuming the same recovery id finishes cleanup cleanly.
                        done = gg_lock.upgrade_offline(
                            sub, offline_confirmed=True, resume_id=rid
                        )
                        self.assertEqual(
                            (done["status"], done["commit_state"]),
                            ("completed", "committed"),
                            done,
                        )
                        self.assertFalse((sub / gg_lock.ACTIVE_NAME).exists())

    def test_corrupted_completed_receipt_on_active_resume_is_indeterminate(self):
        # I-01 r1: active recovery left after 30-completed whose receipt is
        # tampered to (a) ID-only dict, (b) JSON array [], or (c) deep JSON
        # must report blocked/indeterminate without raising and preserve evidence.
        cases = (
            ("ids_only_dict", "commit_state_unverifiable:stage_schema"),
            ("json_array", "commit_state_unverifiable:stage_schema"),
            ("deep_json", "commit_state_unverifiable:stage_receipt_unreadable"),
        )
        for kind, expected_reason in cases:
            with self.subTest(kind=kind):
                sub = Path(self.tmp.name) / f"i01-r1-{kind}"
                sub.mkdir()
                (sub / "project.json").write_text('{"schema_version":2,"revision":0}')

                def fail_after_30(stage):
                    if stage == "after_30-completed":
                        raise OSError("simulated post-commit io")

                with patch.object(gg_lock, "_FAULT", fail_after_30):
                    first = gg_lock.upgrade_offline(sub, offline_confirmed=True)

                self.assertEqual(
                    (first["status"], first["commit_state"]),
                    ("blocked", "committed_cleanup_pending"),
                    first,
                )
                self.assertEqual(gg_lock._RECOVERY_CAPS, {})
                rid = first["recovery_id"]
                rdir = sub / ".gg-recovery" / rid
                active = sub / gg_lock.ACTIVE_NAME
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
                active_before = active.read_bytes()
                claim_before = (rdir / "claim.json").read_bytes()

                resumed = gg_lock.upgrade_offline(
                    sub, offline_confirmed=True, resume_id=rid
                )
                self.assertEqual(
                    (resumed["status"], resumed["commit_state"], resumed["reason"]),
                    ("blocked", "indeterminate", expected_reason),
                    resumed,
                )
                self.assertEqual(resumed["recovery_id"], rid)
                self.assertEqual(gg_lock._RECOVERY_CAPS, {})
                self.assertIn(str(rdir), resumed["preserved_paths"])
                self.assertIn(str(active), resumed["preserved_paths"])
                self.assertTrue(active.exists())
                self.assertEqual(active.read_bytes(), active_before)
                self.assertEqual((rdir / "claim.json").read_bytes(), claim_before)
                self.assertEqual(completed_path.read_bytes(), corrupted)
                for stage in ("00-prepared", "10-quarantined", "20-installed"):
                    self.assertTrue((rdir / f"{stage}.json").exists())

    def test_failed_recovery_releases_own_guard_for_in_process_resume(self):
        # I-02: failure in _recovery_new or _recovery_resume must release
        # only this call's guard handles and registry entry, keep on-disk
        # recovery records intact, and allow same-process resume without
        # _kill_recovery_caps().
        gg_lock.install_new(self.root)
        self._project()
        self._replace_guard()
        old_lock_id = gg_fs.identity(self.root / ".gg-lock", kind="directory")

        # 1) _recovery_new fails at stage 10 quarantine_failed.
        def fail_quarantine(src, dst, **kw):
            if Path(dst).name == "original-lock":
                return gg_fs.FsWriteResult(
                    "not_installed", "permission_denied", dst,
                    preserved_paths=[str(src)],
                )
            return orig_rename(src, dst, **kw)

        orig_rename = gg_fs.rename_noreplace
        with patch.object(gg_fs, "rename_noreplace", side_effect=fail_quarantine):
            first = gg_lock.upgrade_offline(self.root, offline_confirmed=True)
        self.assertEqual(
            (first["status"], first["reason"], first["commit_state"]),
            ("blocked", "quarantine_failed:permission_denied", "not_committed"),
        )
        rid = first["recovery_id"]
        self.assertEqual(gg_lock._RECOVERY_CAPS, {})
        # On-disk recovery evidence must be preserved.
        self.assertTrue((self.root / gg_lock.ACTIVE_NAME).exists())
        self.assertTrue((self._rdir(rid) / "claim.json").exists())
        self.assertTrue((self._rdir(rid) / "00-prepared.json").exists())
        self.assertTrue((self._rdir(rid) / "guard").exists())

        # 2) Resume fails before rec_cap registration (_validate_chain):
        # the already-locked rfd must still be released.
        with patch.object(
            gg_lock, "_validate_chain",
            side_effect=gg_lock.LockError("damaged", "transient_chain_error"),
        ):
            pre_cap_fail = gg_lock.upgrade_offline(
                self.root, offline_confirmed=True, resume_id=rid
            )
        self.assertEqual(
            (pre_cap_fail["status"], pre_cap_fail["reason"], pre_cap_fail["commit_state"]),
            ("blocked", "transient_chain_error", "not_committed"),
        )
        self.assertEqual(gg_lock._RECOVERY_CAPS, {})

        # 3) Resume fails after stage 20 installs and locks _new_fd:
        # both _fd and _new_fd must be released for same-process retry.
        def fail_after_install(stage):
            if stage == "after_install":
                raise OSError("transient post-install io")

        with patch.object(gg_lock, "_FAULT", fail_after_install):
            post_install_fail = gg_lock.upgrade_offline(
                self.root, offline_confirmed=True, resume_id=rid
            )
        self.assertEqual(
            (post_install_fail["status"], post_install_fail["commit_state"]),
            ("blocked", "not_committed"),
        )
        self.assertEqual(gg_lock._RECOVERY_CAPS, {})
        self.assertTrue((self.root / gg_lock.ACTIVE_NAME).exists())

        # 4) Another holder's guard and registry entry must stay untouched
        # when our resume fails with recovery_guard_busy.
        port = gg_lock._PORT
        other_fd = port.open_guard(self._rdir(rid) / "guard")
        port.lock(other_fd)
        sentinel = gg_lock._RecoveryCapability()
        sentinel.released = False
        gg_lock._RECOVERY_CAPS[id(sentinel)] = sentinel
        try:
            busy = gg_lock.upgrade_offline(
                self.root, offline_confirmed=True, resume_id=rid
            )
            self.assertEqual(busy["status"], "blocked")
            self.assertTrue(busy["reason"].startswith("recovery_guard"), busy)
            self.assertIn(id(sentinel), gg_lock._RECOVERY_CAPS)
            self.assertFalse(sentinel.released)
            # Confirm other_fd still holds the OS lock.
            probe_fd = port.open_guard(self._rdir(rid) / "guard")
            try:
                with self.assertRaises(OSError):
                    port.lock(probe_fd)
            finally:
                os.close(probe_fd)
        finally:
            gg_lock._RECOVERY_CAPS.pop(id(sentinel), None)
            port.unlock(other_fd)
            os.close(other_fd)

        # 5) Same-process resume without _kill_recovery_caps() completes.
        done = gg_lock.upgrade_offline(
            self.root, offline_confirmed=True, resume_id=rid
        )
        self.assertEqual(
            (done["status"], done["commit_state"]),
            ("completed", "committed"),
            done,
        )
        self.assertEqual(gg_lock._RECOVERY_CAPS, {})
        self._assert_valid_chain(rid)
        self.assertTrue(gg_fs.same_identity(
            gg_fs.identity(self._rdir(rid) / "original-lock", kind="directory"),
            old_lock_id,
        ))
        self.assertFalse((self.root / gg_lock.ACTIVE_NAME).exists())
        with gg_lock.Lock(self.root):
            pass


if __name__ == "__main__":
    unittest.main()
