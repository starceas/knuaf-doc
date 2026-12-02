"""Runner-contract meta tests (repair-N1).

Every test copies the public tree to a disposable folder, changes the
*environment* (interpreter flags, PYTHONPATH, GG_VALIDATION_NESTED, or a
documented synthetic patch — never the real candidate), runs
``tools/run_validation.py`` as a subprocess, and asserts the N1 exit and
JSON contract.

The whole class skips inside a nested run (GG_VALIDATION_NESTED is set
by the spawning test), because every test here spawns runner
subprocesses — skipping prevents unbounded recursion.  Its test IDs are
the runner's ``ALLOWED_NESTED_SKIP_IDS`` entries; that finite list and
its purpose are documented in docs/validation/REGRESSIONS.md and the
runner docstring.  An ``-S`` interpreter flag is used to simulate a
dependency-less environment without installing or removing anything.
"""
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests._harness import (
    GATE_TEST_ID, ContractCase, REPO_ROOT, copy_isolated_tree,
    copy_public_tree)

NESTED = "GG_VALIDATION_NESTED"
NATIVE_TID = GATE_TEST_ID
NATIVE_REASON = "native Windows+NTFS required — withheld"


# Diagnostic sink for the nested runs, deliberately OUTSIDE the disposable
# copy tree and outside the TemporaryDirectory that owns it: the directory
# is deleted at test end, so a report written beside the copy would never reach
# CI's artifact upload.  The workflow uploads <tempdir>/knuaf-nested-reports/*.
_REPORT_ROOT = Path(tempfile.gettempdir()) / "knuaf-nested-reports"


def _report_path(root, name):
    _REPORT_ROOT.mkdir(parents=True, exist_ok=True)
    return _REPORT_ROOT / f"{Path(root).parent.name}-{name}"


def _run(root, *, args=(), interpreter_flags=(), env_extra=None):
    """Nested run: GG_VALIDATION_NESTED=1 is always set (the sanctioned
    value); only meaningful with --runtime-only."""
    env = dict(os.environ)
    env[NESTED] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if env_extra:
        env.update(env_extra)
    out = _report_path(root, "nested-report.json")
    proc = subprocess.run(
        [sys.executable, *interpreter_flags,
         str(Path(root) / "tools" / "run_validation.py"),
         *args, "--json", str(out)],
        cwd=root, capture_output=True, text=True, encoding="utf-8", env=env)
    # Always written, even when empty: CI uploads these next to the report so
    # a failing nested run leaves its stderr behind (the copy itself is gone).
    _report_path(root, "nested-report.stderr").write_text(
        proc.stderr or "", encoding="utf-8")
    report = (json.loads(out.read_text(encoding="utf-8"))
              if out.exists() else None)
    return proc, report


def _run_unnested(root, *, args=(), interpreter_flags=(), env_extra=None):
    """Run WITHOUT setting NESTED — simulates an operator invocation."""
    env = dict(os.environ)
    env.pop(NESTED, None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    if env_extra:
        env.update(env_extra)
    out = _report_path(root, "unnested-report.json")
    proc = subprocess.run(
        [sys.executable, *interpreter_flags,
         str(Path(root) / "tools" / "run_validation.py"),
         *args, "--json", str(out)],
        cwd=root, capture_output=True, text=True, encoding="utf-8", env=env)
    # Always written, even when empty: CI uploads these next to the report so
    # a failing nested run leaves its stderr behind (the copy itself is gone).
    _report_path(root, "unnested-report.stderr").write_text(
        proc.stderr or "", encoding="utf-8")
    report = (json.loads(out.read_text(encoding="utf-8"))
              if out.exists() else None)
    return proc, report


def _failed(report):
    """The nested run's failed entries as short ``id (detail)`` text.

    Parent assertions carry this so a contract failure names the child run's
    own failing test instead of only a count.  When no ordinary entry failed
    (a fixture, accounting or inventory cause), the verdict causes are shown
    instead.  The full nested report and stderr are kept under
    ``_REPORT_ROOT``, outside the disposable copy.
    """
    if not report:
        return "<no nested report>"
    rows = []
    for entry in report.get("runtime", {}).get("entries", []):
        if entry.get("category") != "failed":
            continue
        detail = " ".join(str(entry.get("detail", "")).split())
        rows.append("%s (%s)" % (entry.get("test"), detail[:200]))
    if not rows:
        return "<no failed entry> causes=%r" % (report.get("causes"),)
    return "failed in nested run: " + "; ".join(rows)


def _runner_module():
    """Load the candidate's run_validation.py for pure in-process
    classification checks (no subprocess, no recursion)."""
    spec = importlib.util.spec_from_file_location(
        "run_validation_under_test",
        REPO_ROOT / "tools" / "run_validation.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@unittest.skipIf(os.environ.get(NESTED),
                 "contract meta tests do not recurse inside a nested run")
class RunnerContractTests(ContractCase):
    """IDs are pinned in run_validation.ALLOWED_NESTED_SKIP_IDS."""

    def _public_copy(self, prefix):
        tmp = tempfile.TemporaryDirectory(prefix=prefix)
        self.addCleanup(tmp.cleanup)
        return copy_public_tree(Path(tmp.name) / "public")

    def _isolated_copy(self, prefix):
        """Disposable copy holding only the scenario's own cases: the real
        runner, the real gate module pruned to the gate test, and no other
        test module.  An unrelated product test cannot reach these
        scenarios' verdicts; a runner contract defect still does."""
        tmp = tempfile.TemporaryDirectory(prefix=prefix)
        self.addCleanup(tmp.cleanup)
        return copy_isolated_tree(Path(tmp.name) / "public")

    def test_missing_dependencies_block_run(self):
        """N1-02: with -S (no site-packages) the final runner must exit
        nonzero with runtime.status=not_run_dependency — a missing
        required dependency is a readiness failure, not a skip."""
        root = self._public_copy("knuaf-n1deps-")
        proc, rep = _run_unnested(root, interpreter_flags=("-S",))
        self.assertIsNotNone(rep, proc.stderr)
        self.assertNotEqual(0, proc.returncode, proc.stdout)
        self.assertEqual("default", rep["mode"])
        self.assertEqual("not_run_dependency", rep["runtime"]["status"])
        self.assertEqual(0, rep["runtime"]["tests_run"])
        self.assertFalse(rep["full_validation_completed"])
        # the dependency diagnostics must be present in the JSON — a bare
        # nonzero exit or a bundle failure alone would not prove this.
        missing = {r["dist"] for r in rep["dependency"]["failed"]
                   if r["status"] == "missing"}
        self.assertTrue({"openpyxl", "python-docx", "pypdf"} <= missing,
                        rep["dependency"]["failed"])
        self.assertTrue(any("dependency not ready" in c
                            for c in rep["causes"]["incomplete"]),
                        rep["causes"])
        # Windows-only COM support must never become a missing dependency
        # on another platform, but Windows cannot silently exclude it.
        excluded = {row["dist"]: row for row in rep["dependency"]["not_applicable"]}
        if sys.platform == "win32":
            self.assertIn("pywin32", missing)
            self.assertNotIn("pywin32", excluded)
        else:
            self.assertNotIn("pywin32", missing)
            self.assertEqual(excluded["pywin32"]["declared_platform"], "win32")
        # pure dependency failure (bundle check out of the way) maps to
        # incomplete/exit 3 — and the nested path is not exempt either.
        root2 = self._public_copy("knuaf-n1deps2-")
        proc2, rep2 = _run(root2, args=("--runtime-only",),
                           interpreter_flags=("-S",))
        self.assertIsNotNone(rep2, proc2.stderr)
        self.assertEqual(3, proc2.returncode, proc2.stdout)
        self.assertEqual("incomplete", rep2["verdict"])
        self.assertEqual("not_run_dependency", rep2["runtime"]["status"])

    def test_dependency_stub_versions(self):
        """N1-03: synthetic stubs prove each failure form — importable
        but out-of-range version, and importable but version
        unverifiable — are readiness failures on THIS interpreter."""
        tmp = tempfile.TemporaryDirectory(prefix="knuaf-n1stub-")
        self.addCleanup(tmp.cleanup)
        root = copy_public_tree(Path(tmp.name) / "public")
        stub = Path(tmp.name) / "stub"
        (stub / "openpyxl").mkdir(parents=True)
        (stub / "openpyxl" / "__init__.py").write_text(
            "# synthetic stub\n", encoding="utf-8")
        distinfo = stub / "openpyxl-9.9.9.dist-info"
        distinfo.mkdir()
        (distinfo / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: openpyxl\nVersion: 9.9.9\n",
            encoding="utf-8")
        proc, rep = _run(root, args=("--runtime-only",),
                         interpreter_flags=("-S",),
                         env_extra={"PYTHONPATH": str(stub)})
        self.assertIsNotNone(rep, proc.stderr)
        self.assertEqual(3, proc.returncode, proc.stdout)
        rows = {r["dist"]: r for r in rep["dependency"]["failed"]}
        self.assertEqual("unsupported-version",
                         rows["openpyxl"]["status"], rows)
        self.assertEqual("9.9.9", rows["openpyxl"]["version"])
        # same stub without dist metadata: import succeeds but the
        # declared version range cannot be verified -> still not ready.
        for p in distinfo.iterdir():
            p.unlink()
        distinfo.rmdir()
        proc2, rep2 = _run(root, args=("--runtime-only",),
                           interpreter_flags=("-S",),
                           env_extra={"PYTHONPATH": str(stub)})
        self.assertIsNotNone(rep2, proc2.stderr)
        self.assertEqual(3, proc2.returncode)
        rows2 = {r["dist"]: r for r in rep2["dependency"]["failed"]}
        self.assertEqual("installed-version-unchecked",
                         rows2["openpyxl"]["status"], rows2)

    def test_injected_skip_blocks_success(self):
        """N1-04: one ordinary unittest skip in a synthetic copy must
        turn the run incomplete — only the allowlisted IDs may skip."""
        injected = '''\
import unittest

class InjectedSkip(unittest.TestCase):
    def test_injected(self):
        self.skipTest("synthetic injected skip")
'''
        root = self._isolated_copy("knuaf-n1skip-")
        (root / "tests" / "test_injected_skip.py").write_text(
            injected, encoding="utf-8")
        proc, rep = _run(root, args=("--runtime-only",))
        self.assertIsNotNone(rep, proc.stderr)
        self.assertNotEqual(0, proc.returncode, _failed(rep))
        skipped = {s["test"] for s in rep["unapproved_skips"]}
        self.assertIn(
            "tests.test_injected_skip.InjectedSkip.test_injected", skipped)
        self.assertTrue(
            any("unapproved test skips" in c
                for c in rep["causes"]["incomplete"]),
            rep["causes"])
        self.assertFalse(rep["full_validation_completed"])
        self.assertFalse(rep["platform_validation_completed"])
        # R2: the external placeholder is classified, so the injected
        # skip is the sole blocker — deterministically incomplete/3.
        self.assertEqual("incomplete", rep["verdict"], _failed(rep))
        self.assertEqual(3, proc.returncode, _failed(rep))
        # the declared gate is approved, not confused with the injection
        self.assertEqual(sys.platform != "win32", NATIVE_TID in {
            s["test"] for s in rep["approved_external_skips"]})
        # a second skip copying the native reason verbatim is NOT exempt:
        # only the exact declared test id qualifies.
        injected2 = injected.replace(
            'self.skipTest("synthetic injected skip")',
            'self.skipTest(%r)' % NATIVE_REASON).replace(
            "InjectedSkip", "CopiedReason")
        root2 = self._isolated_copy("knuaf-n1skip2-")
        (root2 / "tests" / "test_injected_skip2.py").write_text(
            injected2, encoding="utf-8")
        proc2, rep2 = _run(root2, args=("--runtime-only",))
        self.assertIsNotNone(rep2, proc2.stderr)
        self.assertEqual("incomplete", rep2["verdict"], _failed(rep2))
        self.assertEqual(3, proc2.returncode, _failed(rep2))
        self.assertIn(
            "tests.test_injected_skip2.CopiedReason.test_injected",
            {s["test"] for s in rep2["unapproved_skips"]})
        self.assertEqual(sys.platform != "win32", NATIVE_TID in {
            s["test"] for s in rep2["approved_external_skips"]})

    def test_nested_flag_rejected_in_final_mode(self):
        """N1-04: GG_VALIDATION_NESTED non-empty in DEFAULT mode is a
        failed/incomplete run whatever its value; in --runtime-only only
        the exact value '1' is sanctioned."""
        for value in ("1", "yes"):
            with self.subTest(mode="default", value=value):
                root = self._isolated_copy("knuaf-n1flag-")
                proc, rep = _run_unnested(root,
                                          env_extra={NESTED: value})
                self.assertIsNotNone(rep, proc.stderr)
                self.assertNotEqual(0, proc.returncode,
                                    "NESTED=%s: %s" % (value, _failed(rep)))
                self.assertTrue(any(NESTED in c
                                    for c in rep["causes"]["incomplete"]),
                                rep["causes"])
                # default mode also runs the deployment check: it must pass
                # on the isolated tree, or its own failure would win.
                self.assertEqual("pass", rep["bundle"]["status"],
                                 rep["bundle"].get("stdout_tail"))
                self.assertEqual("incomplete", rep["verdict"], _failed(rep))
        with self.subTest(mode="runtime_only", value="bogus"):
            root = self._isolated_copy("knuaf-n1flag-")
            proc, rep = _run_unnested(root, args=("--runtime-only",),
                                      env_extra={NESTED: "bogus"})
            self.assertIsNotNone(rep, proc.stderr)
            self.assertNotEqual(0, proc.returncode, _failed(rep))
            # the bogus flag is the sole incomplete cause in a clean copy
            self.assertTrue(any(NESTED in c
                                for c in rep["causes"]["incomplete"]),
                            rep["causes"])
            self.assertEqual("incomplete", rep["verdict"], _failed(rep))
            self.assertEqual(3, proc.returncode, _failed(rep))
        with self.subTest(mode="runtime_only", value="1"):
            root = self._isolated_copy("knuaf-n1flag-")
            proc, rep = _run(root, args=("--runtime-only",))
            self.assertIsNotNone(rep, proc.stderr)
            # the sanctioned value '1' is accepted: the flag must never
            # appear as an incomplete cause; the native placeholder skip
            # is approved-external so a clean nested run reports ok/0.
            self.assertFalse(any(NESTED in c
                                 for c in rep["causes"]["incomplete"]),
                             rep["causes"])
            self.assertEqual("ok", rep["verdict"], proc.stdout)
            self.assertEqual(0, proc.returncode, proc.stdout)
            self.assertEqual("development_runtime_only",
                             rep["validation_scope"])
            # runtime-only never completes either flag even when clean;
            # the pending gate is still reported separately.
            self.assertFalse(rep["full_validation_completed"])
            self.assertFalse(rep["platform_validation_completed"])
            self.assertEqual(
                [] if sys.platform == "win32" else ["P2-L09-native"],
                [p["gate_id"] for p in rep["pending_external_checks"]])

    def test_xpass_surfaces_as_unexpected(self):
        """N1-05: if a documented defect stops reproducing (XPASS), the
        runner must report it as an unexpected failure — never pass.

        No real defect is open anymore (H9/R6 fixed in this candidate),
        so the open-defect scenario is wholly synthetic and confined to
        the copy: its inventory gains a fake open defect (SYNTH-XPASS)
        whose test feeds ``expect_baseline_defect`` an observation that
        already matches the desired contract — the baseline signature
        cannot reproduce — so the harness fails it as an "unexpected
        pass" exactly like a real stopped-reproducing defect.  The
        exercise is deterministic regardless of production defect
        state."""
        injected = '''\
from tests._harness import ContractCase


class SyntheticXpass(ContractCase):
    def test_synthetic_xpass(self):
        self.expect_baseline_defect(
            "SYNTH-XPASS", gate="P3",
            spec="synthetic open defect: 2 + 2 == 5",
            observed=4,
            defect_match=lambda o: o == 5,
            desired_match=lambda o: o == 4)
'''
        root = self._isolated_copy("knuaf-n1xpass-")
        tid = ("tests.test_synthetic_xpass.SyntheticXpass."
               "test_synthetic_xpass")
        (root / "tests" / "test_synthetic_xpass.py").write_text(
            injected, encoding="utf-8")
        inv_path = root / "tests" / "regression_inventory.json"
        inv = json.loads(inv_path.read_text(encoding="utf-8"))
        inv["defects"].append({
            "id": "SYNTH-XPASS",
            "title": "synthetic open defect for XPASS accounting",
            "applies_to_main": True,
            "status": "open",
            "gate": "P3",
            "evidence_type": "runtime",
            "baseline_signature": "2 + 2 == 5",
            "test": tid})
        inv_path.write_text(
            json.dumps(inv, ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8")
        proc, rep = _run(root, args=("--runtime-only",))
        self.assertIsNotNone(rep, proc.stderr)
        self.assertEqual(1, proc.returncode, proc.stdout)
        self.assertEqual("unexpected_failures", rep["verdict"])
        self.assertEqual(1, rep["runtime"]["unexpected_failed"])
        failed = {e["test"]: e for e in rep["runtime"]["entries"]
                  if e["category"] == "failed"}
        self.assertIn(tid, failed)
        self.assertIn("unexpected pass", failed[tid]["detail"])
        # the documented open defect is also reported not-reproduced —
        # both XPASS signals must fire, never a silent pass
        self.assertTrue(
            any("SYNTH-XPASS" in w and "was not reproduced" in w
                for w in rep["inventory_warnings"]),
            rep["inventory_warnings"])

    def test_fixed_defect_mapping_required(self):
        """P1: a defect marked fixed whose regression test silently
        disappears must surface as an inventory mismatch — a green suite
        cannot be built by deleting the evidence test."""
        root = self._public_copy("knuaf-p1fix-")
        gate = root / "tests" / "test_question_gate.py"
        src = gate.read_text(encoding="utf-8")
        patched = src.replace(
            "def test_unknown_answer_reaches_help",
            "def disabled_unknown_answer_reaches_help")
        self.assertNotEqual(src, patched,
                            "test rename patch did not apply to the copy")
        gate.write_text(patched, encoding="utf-8")
        proc, rep = _run(root, args=("--runtime-only",))
        self.assertIsNotNone(rep, proc.stderr)
        self.assertEqual(1, proc.returncode, proc.stdout)
        self.assertEqual("unexpected_failures", rep["verdict"])
        self.assertTrue(any("H8" in w and "did not run" in w
                            for w in rep["inventory_warnings"]),
                        rep["inventory_warnings"])

    def test_unexpected_failure_beats_incomplete(self):
        """N1-05: an unexpected failure plus an unapproved skip keeps
        BOTH diagnostics; verdict priority is unexpected_failures."""
        injected = '''\
import unittest

class InjectedBad(unittest.TestCase):
    def test_fails(self):
        self.fail("synthetic injected failure")

    def test_skips(self):
        self.skipTest("synthetic injected skip")
'''
        root = self._isolated_copy("knuaf-n1both-")
        (root / "tests" / "test_injected_bad.py").write_text(
            injected, encoding="utf-8")

        # R2 regression for the observed recorder blindness: a failed
        # subTest must surface as a failed parent entry — R1's runner
        # recorded 243 entries for 244 started tests and reported
        # unexpected_failed=0 while unittest said FAILED(failures=1).
        subfail = '''\
import unittest

class InjectedSubtest(unittest.TestCase):
    def test_parent(self):
        for i in range(2):
            with self.subTest(i=i):
                if i:
                    self.fail("synthetic subtest failure")
'''
        root2 = self._isolated_copy("knuaf-r2sub-")
        (root2 / "tests" / "test_injected_subtest.py").write_text(
            subfail, encoding="utf-8")

        # R2 scoped default run: the isolated tree has no meta-test file to
        # recurse into, so the inner DEFAULT run is safe by construction
        # (NESTED cannot be set in default mode — that would be an
        # incomplete cause by contract).
        root3 = self._isolated_copy("knuaf-r2scoped-")

        # injected subtest failure PLUS the pending native skip in
        # default mode: failure wins (exit 1), both flags false, the
        # pending fact stays visible — never a repeat of R1's 0.
        root4 = self._isolated_copy("knuaf-r2subd-")
        (root4 / "tests" / "test_injected_subtest.py").write_text(
            subfail, encoding="utf-8")

        # R3: deployment check failure control — folded in here so the
        # nested-skip allowlist stays at its original ten IDs (a separate
        # method would need an eleventh).  A missing deployment payload
        # must report bundle=fail and verdict unexpected_failures (exit 1).
        root5 = self._isolated_copy("knuaf-r3deployment-")
        disposition_path = root5 / "docs" / "asset-disposition.json"
        disposition = json.loads(disposition_path.read_text(encoding="utf-8"))
        disposition["assets"].append({
            "path": "S0/scripts/__missing_deployment_control__.py",
            "disposition": "배포"})
        disposition_path.write_text(
            json.dumps(disposition, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")

        # All five copies are prepared above; their runs are independent
        # (separate disposable roots, uniquely named report files), so they
        # execute concurrently.  Run sequentially they held one CI shard for
        # 88-108 minutes.  Every assertion below is unchanged and checked in
        # the original order.  KNUAF_NESTED_WORKERS caps the concurrency on a
        # shared workstation (results are identical; only wall time changes).
        workers = int(os.environ.get("KNUAF_NESTED_WORKERS", "5"))
        with ThreadPoolExecutor(max_workers=max(1, min(5, workers))) as pool:
            jobs = [pool.submit(_run, root, args=("--runtime-only",)),
                    pool.submit(_run, root2, args=("--runtime-only",)),
                    pool.submit(_run_unnested, root3),
                    pool.submit(_run_unnested, root4),
                    pool.submit(_run_unnested, root5)]
            ((proc, rep), (proc2, rep2), (proc3, rep3), (proc4, rep4),
             (proc5, rep5)) = [job.result() for job in jobs]

        self.assertIsNotNone(rep, proc.stderr)
        self.assertEqual(1, proc.returncode, _failed(rep))
        self.assertEqual("unexpected_failures", rep["verdict"], _failed(rep))
        self.assertTrue(rep["causes"]["unexpected"])
        self.assertTrue(rep["causes"]["incomplete"])
        skipped = {s["test"] for s in rep["unapproved_skips"]}
        self.assertIn(
            "tests.test_injected_bad.InjectedBad.test_skips", skipped)

        self.assertIsNotNone(rep2, proc2.stderr)
        self.assertEqual(1, proc2.returncode, _failed(rep2))
        self.assertEqual("unexpected_failures", rep2["verdict"], _failed(rep2))
        pid = ("tests.test_injected_subtest.InjectedSubtest."
               "test_parent")
        byid = {e["test"]: e for e in rep2["runtime"]["entries"]}
        self.assertIn(pid, byid)
        self.assertEqual("failed", byid[pid]["category"])
        ev_types = [e["type"] for e in byid[pid].get("events", [])]
        self.assertIn("subtest_failure", ev_types)
        # parent counted once as a started test and once as failed
        self.assertEqual(rep2["runtime"]["tests_run"],
                         len(rep2["runtime"]["entries"]))
        self.assertGreaterEqual(rep2["runtime"]["failure_events"], 1)
        self.assertFalse(rep2["runtime"]["accounting"]["errors"])

        self.assertIsNotNone(rep3, proc3.stderr)
        self.assertEqual("ok" if sys.platform == "win32" else "ok_platform_scoped", rep3["verdict"],
                         _failed(rep3))
        self.assertEqual(0, proc3.returncode, _failed(rep3))
        self.assertEqual("current_platform", rep3["validation_scope"])
        self.assertTrue(rep3["platform_validation_completed"])
        self.assertEqual(sys.platform == "win32", rep3["full_validation_completed"])
        self.assertEqual(0, rep3["runtime"]["unexpected_failed"])
        self.assertEqual(rep3["runtime"]["tests_run"],
                         len(rep3["runtime"]["entries"]),
                         "one terminal entry per started parent")
        # exact sole pending gate, and the skip record is preserved
        self.assertEqual(
            [] if sys.platform == "win32" else [{"gate_id": "P2-L09-native", "status": "not_run",
              "support": "withheld", "implementation": "placeholder_only",
              "test_id": NATIVE_TID,
              "required_environment": "native Windows+NTFS",
              "reason": NATIVE_REASON,
              "observed_platform": sys.platform}],
            rep3["pending_external_checks"])
        self.assertEqual(
            [] if sys.platform == "win32" else [{"test": NATIVE_TID, "reason": NATIVE_REASON,
              "rule": "P2-L09-native accepted external placeholder",
              "gate_id": "P2-L09-native"}],
            rep3["approved_external_skips"])
        self.assertNotIn(NATIVE_TID, {s["test"]
                                      for s in rep3["unapproved_skips"]})
        # the skipped record itself stays visible in entries
        nat = {e["test"]: e for e in rep3["runtime"]["entries"]
               if e["test"] == NATIVE_TID}
        self.assertEqual("passed" if sys.platform == "win32" else "skipped",
                         nat[NATIVE_TID]["category"])

        self.assertIsNotNone(rep4, proc4.stderr)
        self.assertEqual("unexpected_failures", rep4["verdict"], _failed(rep4))
        self.assertEqual(1, proc4.returncode, _failed(rep4))
        self.assertFalse(rep4["platform_validation_completed"])
        self.assertFalse(rep4["full_validation_completed"])
        self.assertEqual(1, rep4["runtime"]["unexpected_failed"], _failed(rep4))
        self.assertIn(pid, {e["test"]
                            for e in rep4["runtime"]["entries"]
                            if e["category"] == "failed"})
        self.assertEqual(
            [] if sys.platform == "win32" else ["P2-L09-native"],
            [p["gate_id"] for p in rep4["pending_external_checks"]])

        self.assertIsNotNone(rep5, proc5.stderr)
        self.assertEqual("default", rep5["mode"])
        self.assertEqual("fail", rep5["bundle"]["status"], rep5["bundle"])
        self.assertEqual({
            "workspace_matches_commit": "unchecked",
            "local_result": "reference_only",
            "official_evidence_requires": ["ci_run_url", "ci_head_sha"],
        }, rep5["commit_evidence"])
        self.assertIn(
            "commit_evidence=unchecked local_result=reference_only "
            "official_evidence=ci_run_record_with_sha", proc5.stdout)
        self.assertEqual("unexpected_failures", rep5["verdict"], _failed(rep5))
        self.assertIn("asset_disposition:deployment_missing_payload",
                      rep5["bundle"]["stdout_tail"])
        self.assertEqual(1, proc5.returncode, _failed(rep5))
        self.assertTrue(any("bundle" in c
                            for c in rep5["causes"]["unexpected"]),
                        rep5["causes"])
        self.assertFalse(rep5["platform_validation_completed"])
        self.assertFalse(rep5["full_validation_completed"])


class RunnerAccountingTests(unittest.TestCase):
    """Pure, non-recursing controls for the R2 outcome accounting and
    the fail-closed external-gate classifier.

    These run synthetic unittest suites through RecordingResult and call
    the runner's pure functions in-process — no subprocess is spawned,
    so they execute identically inside a nested run and need no entry in
    ALLOWED_NESTED_SKIP_IDS.  Platform branches use mock.patch.object on
    sys.platform — labeled simulations, not native execution.
    """

    @classmethod
    def setUpClass(cls):
        cls.rv = _runner_module()

    def _summarize(self, *cases):
        suite = unittest.TestSuite()
        for c in cases:
            suite.addTests(unittest.TestLoader().loadTestsFromTestCase(c))
        result = unittest.TextTestRunner(
            stream=io.StringIO(), verbosity=0,
            resultclass=self.rv.RecordingResult).run(suite)
        return self.rv._summarize_result(result, {})

    def _gate(self, entries, platform="darwin"):
        with mock.patch.object(sys, "platform", platform):
            return self.rv._evaluate_external_gate(entries, True)

    # -- outcome recording robustness ------------------------------------

    def test_formatter_failure_keeps_original_error(self):
        """A traceback formatter that dies must not lose the outcome.

        Reproduces 2026-10-22: Python 3.15 formats inside
        ``addError``/``addFailure`` and probes the module directory of
        each frame; with the run's disposable copy removed it raised
        ``FileNotFoundError`` and the gate died without naming the
        failing test, hiding the original ``ModuleNotFoundError``.
        """
        class T(unittest.TestCase):
            def test_import_missing_module(self):
                raise ModuleNotFoundError("No module named 'tests.gone'",
                                          name="tests.gone")

        suite = unittest.TestSuite()
        suite.addTests(unittest.TestLoader().loadTestsFromTestCase(T))
        gone = FileNotFoundError(
            2, "No such file or directory", "/gone/copy/tests")
        with mock.patch.object(unittest.TestResult, "_exc_info_to_string",
                               side_effect=gone) as fmt:
            result = unittest.TextTestRunner(
                stream=io.StringIO(), verbosity=0,
                resultclass=self.rv.RecordingResult).run(suite)
        self.assertTrue(fmt.called)
        rep = self.rv._summarize_result(result, {})
        e = rep["entries"][0]
        self.assertTrue(e["test"].endswith("test_import_missing_module"))
        self.assertEqual("failed", e["category"])
        self.assertEqual(1, rep["tests_run"])
        self.assertEqual(1, rep["unexpected_failed"])
        # The original error survives: type, message and the failing id.
        self.assertIn("ModuleNotFoundError", e["detail"])
        self.assertIn("tests.gone", e["detail"])
        # The formatter failure is recorded, not swallowed silently.
        self.assertIn("traceback formatting failed", e["detail"])
        self.assertIn("FileNotFoundError", e["detail"])
        self.assertEqual([], rep["accounting"]["errors"])

    # -- parent/subtest accounting ---------------------------------------

    def test_failed_subtest_makes_parent_failed_once(self):
        """R1 defect shape: a failed subTest previously vanished from
        records (243 entries for 244 started, unexpected_failed=0)."""
        class T(unittest.TestCase):
            def test_parent(self):
                for i in range(2):
                    with self.subTest(i=i):
                        if i:
                            self.fail("boom")
        rep = self._summarize(T)
        e = rep["entries"][0]
        self.assertTrue(e["test"].endswith("test_parent"))
        self.assertEqual("failed", e["category"])
        self.assertIn("subtest_failure",
                      [ev["type"] for ev in e["events"]])
        self.assertEqual(1, rep["tests_run"])
        self.assertEqual(1, len(rep["entries"]))
        self.assertEqual(1, rep["unexpected_failed"])
        self.assertEqual(1, rep["failure_events"])
        self.assertEqual([], rep["accounting"]["errors"])

    def test_multiple_failed_subtests_one_failed_parent(self):
        class T(unittest.TestCase):
            def test_parent(self):
                for i in range(3):
                    with self.subTest(i=i):
                        if i:
                            self.fail("boom %d" % i)
        rep = self._summarize(T)
        self.assertEqual(1, rep["unexpected_failed"])
        self.assertEqual(2, rep["failure_events"])
        self.assertEqual([], rep["accounting"]["errors"])

    def test_subtest_error_and_skip_mixed_precedence(self):
        class T(unittest.TestCase):
            def test_parent(self):
                with self.subTest(x=1):
                    raise RuntimeError("err")
                with self.subTest(x=2):
                    self.skipTest("later skip")
        rep = self._summarize(T)
        e = rep["entries"][0]
        # failure/error beats skip; both events preserved for diagnostics
        self.assertEqual("failed", e["category"])
        self.assertEqual({"subtest_error", "subtest_skip"},
                         {ev["type"] for ev in e["events"]})
        self.assertEqual(0, rep["skipped"])
        self.assertEqual([], rep["accounting"]["errors"])

    def test_skipped_subtests_make_parent_skipped(self):
        class T(unittest.TestCase):
            def test_parent(self):
                with self.subTest(x=1):
                    self.skipTest("only skip")
        rep = self._summarize(T)
        e = rep["entries"][0]
        self.assertEqual("skipped", e["category"])
        self.assertEqual("only skip", e["detail"])
        self.assertEqual(1, rep["skipped"])
        self.assertEqual(0, rep["unexpected_failed"])
        self.assertEqual([], rep["accounting"]["errors"])

    def test_clean_subtests_do_not_inflate_counts(self):
        class T(unittest.TestCase):
            def test_parent(self):
                for i in range(3):
                    with self.subTest(i=i):
                        pass
        rep = self._summarize(T)
        self.assertEqual(1, rep["tests_run"])
        self.assertEqual(1, len(rep["entries"]))
        self.assertEqual("passed", rep["entries"][0]["category"])
        self.assertEqual(3, len(rep["entries"][0]["events"]))
        self.assertEqual(0, rep["unexpected_failed"])

    # -- fixture events -----------------------------------------------------

    def test_class_fixture_error_is_fixture_event(self):
        class T(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                raise RuntimeError("class boom")
            def test_never(self):
                pass
        rep = self._summarize(T)
        self.assertEqual(0, rep["tests_run"])
        self.assertEqual([], rep["entries"])
        self.assertEqual(1, rep["unexpected_failed"])  # fixture counts
        fx = rep["fixture_events"]
        self.assertEqual(1, len(fx))
        self.assertEqual("error", fx[0]["type"])
        self.assertIn("setUpClass", fx[0]["test"])
        self.assertEqual([], rep["accounting"]["errors"])

    def test_class_fixture_skip_is_fixture_event(self):
        class T(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                raise unittest.SkipTest("class skip")
            def test_never(self):
                pass
        rep = self._summarize(T)
        self.assertEqual(0, rep["tests_run"])
        fx = rep["fixture_events"]
        self.assertEqual(1, len(fx))
        self.assertEqual("skip", fx[0]["type"])
        self.assertEqual(0, rep["unexpected_failed"])
        self.assertEqual(0, rep["skipped"])
        self.assertEqual([], rep["accounting"]["errors"])

    # -- expectedFailure / unexpectedSuccess --------------------------------

    def test_expected_failure_is_unexpected_failure(self):
        class T(unittest.TestCase):
            @unittest.expectedFailure
            def test_xf(self):
                self.fail("documented elsewhere — not a KNOWN_DEFECTS row")
        rep = self._summarize(T)
        self.assertEqual(1, rep["unexpected_failed"])
        self.assertEqual("failed", rep["entries"][0]["category"])
        self.assertEqual([], rep["accounting"]["errors"])

    def test_unexpected_success_is_unexpected_failure(self):
        class T(unittest.TestCase):
            @unittest.expectedFailure
            def test_xp(self):
                pass
        rep = self._summarize(T)
        self.assertEqual(1, rep["unexpected_failed"])
        self.assertEqual("failed", rep["entries"][0]["category"])
        self.assertEqual([], rep["accounting"]["errors"])

    # -- external-gate classification (pure, labeled platform simulation) ---

    def _skipped_gate_entry(self, reason=NATIVE_REASON):
        return {"test": NATIVE_TID, "category": "skipped",
                "detail": reason}

    def test_gate_approved_exact_skip_darwin(self):
        approved, warnings, obs = self._gate([self._skipped_gate_entry()])
        self.assertEqual(1, len(approved))
        self.assertEqual(NATIVE_TID, approved[0]["test"])
        self.assertEqual("P2-L09-native", approved[0]["gate_id"])
        self.assertEqual([], warnings)
        self.assertIsNotNone(obs)

    def test_gate_approved_exact_skip_linux(self):
        approved, warnings, _ = self._gate([self._skipped_gate_entry()],
                                           platform="linux")
        self.assertEqual(1, len(approved))
        self.assertEqual([], warnings)

    def test_gate_wrong_reason_not_approved(self):
        approved, warnings, _ = self._gate(
            [self._skipped_gate_entry(reason="some other reason")])
        self.assertEqual([], approved)
        self.assertEqual([], warnings)  # stays an ordinary unapproved skip

    def test_gate_skip_on_win32_not_approved(self):
        # simulated platform only — never a native claim
        approved, warnings, _ = self._gate(
            [self._skipped_gate_entry()], platform="win32")
        self.assertEqual([], approved)
        self.assertEqual([], warnings)

    def test_gate_native_windows_pass_closes_pending(self):
        entry = {"test": NATIVE_TID, "category": "passed"}
        with mock.patch.object(sys, "platform", "win32"):
            approved, warnings, observation = self.rv._evaluate_external_gate(
                [entry], True)
            pending = self.rv._pending_external_checks(observation)
        self.assertEqual([], approved)
        self.assertEqual([], warnings)
        self.assertEqual([], pending)

    def test_gate_windows_inventory_mismatches_are_not_exempt(self):
        passed = {"test": NATIVE_TID, "category": "passed"}
        for entries, message in (([], "missing"),
                                 ([passed, passed], "appeared 2 times"),
                                 ([dict(passed, category="known_baseline_defect")], "forged")):
            with self.subTest(entries=entries):
                approved, warnings, _ = self._gate(entries, platform="win32")
                self.assertEqual([], approved)
                self.assertTrue(any(message in warning for warning in warnings), warnings)

    def test_gate_forged_success_is_mismatch(self):
        approved, warnings, _ = self._gate(
            [{"test": NATIVE_TID, "category": "passed"}])
        self.assertEqual([], approved)
        self.assertTrue(any("forged" in w for w in warnings))

    def test_gate_forged_known_defect_is_mismatch(self):
        approved, warnings, _ = self._gate(
            [{"test": NATIVE_TID, "category": "known_baseline_defect"}])
        self.assertEqual([], approved)
        self.assertTrue(any("forged" in w for w in warnings))

    def test_gate_missing_id_is_mismatch(self):
        approved, warnings, obs = self._gate(
            [{"test": "tests.other.T.test_x", "category": "passed"}])
        self.assertEqual([], approved)
        self.assertTrue(any("missing" in w for w in warnings))
        self.assertIsNone(obs)

    def test_gate_duplicate_id_is_mismatch(self):
        approved, warnings, _ = self._gate(
            [self._skipped_gate_entry(), self._skipped_gate_entry()])
        self.assertEqual(1, len(approved))  # first is still classified
        self.assertTrue(any("appeared 2 times" in w for w in warnings))

    def test_gate_genuine_failure_never_exempt(self):
        approved, warnings, obs = self._gate(
            [{"test": NATIVE_TID, "category": "failed",
              "detail": "native Windows run not recorded"}])
        self.assertEqual([], approved)
        self.assertEqual([], warnings)  # normal failure path, exit 1

    def test_skill_external_input_skips_require_exact_id_and_reason(self):
        for tid, reason in (
            ("test_gg_doi.LiveCall.test_real_doi",
             "실제 Crossref 호출 — GG_DOI_LIVE=1일 때만"),
            ("test_gg_source_register.TestArtifacts.test_p4_snapshot_registers",
             "accepted g005 catalog tree not present"),
            ("tests.test_build_hwpx.BodyFormatTests.test_real_kordoc_body_format",
             "set KNUAF_TEST_KORDOC to an installed kordoc executable"),
        ):
            with self.subTest(test=tid):
                entry = {"test": tid, "category": "skipped", "detail": reason}
                self.assertTrue(self.rv._is_approved_skill_skip(entry))
                self.assertFalse(self.rv._is_approved_skill_skip(
                    dict(entry, test=tid + "_new")))
                self.assertFalse(self.rv._is_approved_skill_skip(
                    dict(entry, detail="missing required dependency")))
                self.assertFalse(self.rv._is_approved_skill_skip(
                    dict(entry, category="failed")))

    def test_windows_only_skill_skips_are_approved_only_on_win32(self):
        expected_ids = {
            "tests.test_skillgaps_wp2_session.OfficeRecoveryTests."
            "test_blocked_message_carries_runnable_recovery_command",
            "tests.test_skillgaps_wp2_session.OfficeRecoveryTests."
            "test_blocked_receipt_on_disk_carries_recovery_command",
            "tests.test_skillgaps_wp2_session.OfficeRecoveryTests."
            "test_non_object_guard_json_is_unreadable_and_recoverable",
            "tests.test_skillgaps_wp2_session.OfficeRecoveryTests."
            "test_cli_recovers_non_object_guard_as_json",
            "tests.test_skillgaps_wp2_session.OfficeRecoveryTests."
            "test_recovery_clears_record_without_touching_job_files",
            "tests.test_skillgaps_wp2_session.OfficeRecoveryTests."
            "test_recovery_refuses_while_a_session_holds_the_lock",
            "tests.test_skillgaps_wp2_session.OfficeRecoveryTests."
            "test_cli_recovery_is_json_and_exit_zero",
        }
        self.assertEqual(
            expected_ids | set(self.rv.WINDOWS_ABSENT_CONDITION_SKIPS),
            set(self.rv.WINDOW_ONLY_SKILL_SKIPS))
        reason = (
            "gg_office_session uses fcntl/AppleScript; Windows uses "
            "gg_office_win without a session guard. These tests use a "
            "mocked transport."
        )
        self.assertEqual(reason, self.rv.WINDOW_ONLY_SKILL_SKIP_REASON)

        for test_id in expected_ids:
            entry = {
                "test": test_id, "category": "skipped", "detail": reason,
            }
            with mock.patch.object(sys, "platform", "win32"):
                self.assertTrue(self.rv._is_approved_skill_skip(entry), test_id)
                self.assertFalse(self.rv._is_approved_skill_skip(
                    dict(entry, test=test_id + "_extra")))
                self.assertFalse(self.rv._is_approved_skill_skip(
                    dict(entry, detail=reason + " changed")))
                self.assertFalse(self.rv._is_approved_skill_skip(
                    dict(entry, events=[{"type": "subtest_skip"}])))
            for platform in ("linux", "darwin"):
                with self.subTest(test=test_id, platform=platform):
                    with mock.patch.object(sys, "platform", platform):
                        self.assertFalse(
                            self.rv._is_approved_skill_skip(entry), test_id)

    def test_windows_absent_condition_skips_are_exact_and_win32_only(self):
        # Classification A: 31 tests whose set-up condition does not exist on
        # Windows, each with its exact runner skip reason.
        expected = {
            "test_gg_delegation.TestDelegationCommands."
            "test_delegate_publish_move_cleans_owned_result_or_reports_location":
                "POSIX directory-move race",
            "test_gg_delegation.TestDelegationCommands."
            "test_directory_moved_outside_before_write_leaves_no_payload":
                "POSIX directory-move race; Windows pins the directory ch"
                "ain without delete sharing (see the Windows test above)",
            "test_gg_delegation.TestDelegationCommands."
            "test_existing_lane_replace_move_cleans_owned_result_or_reports_location":
                "POSIX directory-move race",
            "test_gg_delegation.TestDelegationCommands."
            "test_new_lane_publish_move_cleans_owned_result_or_reports_location":
                "POSIX directory-move race",
            "test_gg_delegation.TestDelegationCommands."
            "test_opened_temp_moved_before_write_reports_pending_without_payload":
                "POSIX file-move race",
            "test_gg_delegation.TestDelegationCommands."
            "test_post_unlink_stat_failure_reports_pending_owned_location":
                "POSIX owned fd cleanup verification",
            "tests.test_p2_lock.ForkExecCase."
            "test_exec_does_not_carry_fd":
                "posix fork required",
            "tests.test_p2_lock.ForkExecCase."
            "test_fork_child_cannot_use_capability":
                "posix fork required",
            "tests.test_p2_lock.ForkExecCase."
            "test_negative_control_child_lock_un_is_detected":
                "posix fork required",
            "tests.test_window_hygiene.DarwinExcelSessionTests."
            "test_app_locks_are_independent":
                "requires native POSIX fcntl locks; Office automation is "
                "not exercised",
            "tests.test_window_hygiene.DarwinExcelSessionTests."
            "test_appleevent_timeout_is_unknown_even_when_script_returned":
                "requires native POSIX fcntl locks; Office automation is "
                "not exercised",
            "tests.test_window_hygiene.DarwinExcelSessionTests."
            "test_clean_and_dirty_existing_documents_block_before_launch_or_open":
                "requires native POSIX fcntl locks; Office automation is "
                "not exercised",
            "tests.test_window_hygiene.DarwinExcelSessionTests."
            "test_existing_document_reason_is_machine_readable":
                "requires native POSIX fcntl locks; Office automation is "
                "not exercised",
            "tests.test_window_hygiene.DarwinExcelSessionTests."
            "test_inflight_crash_and_malformed_lock_fail_closed":
                "requires native POSIX fcntl locks; Office automation is "
                "not exercised",
            "tests.test_window_hygiene.DarwinExcelSessionTests."
            "test_other_cli_cannot_enter_same_app":
                "requires native POSIX fcntl locks; Office automation is "
                "not exercised",
            "tests.test_window_hygiene.DarwinExcelSessionTests."
            "test_prepare_failure_records_unknown_and_preserves":
                "requires native POSIX fcntl locks; Office automation is "
                "not exercised",
            "tests.test_window_hygiene.DarwinExcelSessionTests."
            "test_success_records_document_close_but_no_app_quit":
                "requires native POSIX fcntl locks; Office automation is "
                "not exercised",
            "tests.test_window_hygiene.DarwinExcelSessionTests."
            "test_unconfirmed_zero_exit_is_not_success":
                "requires native POSIX fcntl locks; Office automation is "
                "not exercised",
            "tests.test_window_hygiene.DarwinExcelSessionTests."
            "test_unknown_inventory_blocks":
                "requires native POSIX fcntl locks; Office automation is "
                "not exercised",
            "tests.test_window_hygiene.OfficeJobCleanupTests."
            "test_new_never_opened_job_is_cleaned_under_its_idle_guard":
                "requires native POSIX Office guards",
            "tests.test_window_hygiene.OfficeJobCleanupTests."
            "test_not_attempted_journal_cannot_override_unknown_or_busy_guard":
                "requires native POSIX Office guards",
            "tests.test_window_hygiene.OfficeJobCleanupTests."
            "test_rejected_reentry_preserves_prior_session_and_refuses_cleanup":
                "requires native POSIX Office guards",
            "tests.test_window_hygiene.OfficeSessionTests."
            "test_app_locks_are_independent":
                "requires native POSIX fcntl locks; Office automation is "
                "not exercised",
            "tests.test_window_hygiene.OfficeSessionTests."
            "test_appleevent_timeout_is_unknown_even_when_script_returned":
                "requires native POSIX fcntl locks; Office automation is "
                "not exercised",
            "tests.test_window_hygiene.OfficeSessionTests."
            "test_clean_and_dirty_existing_documents_block_before_launch_or_open":
                "requires native POSIX fcntl locks; Office automation is "
                "not exercised",
            "tests.test_window_hygiene.OfficeSessionTests."
            "test_inflight_crash_and_malformed_lock_fail_closed":
                "requires native POSIX fcntl locks; Office automation is "
                "not exercised",
            "tests.test_window_hygiene.OfficeSessionTests."
            "test_other_cli_cannot_enter_same_app":
                "requires native POSIX fcntl locks; Office automation is "
                "not exercised",
            "tests.test_window_hygiene.OfficeSessionTests."
            "test_prepare_failure_records_unknown_and_preserves":
                "requires native POSIX fcntl locks; Office automation is "
                "not exercised",
            "tests.test_window_hygiene.OfficeSessionTests."
            "test_success_records_document_close_but_no_app_quit":
                "requires native POSIX fcntl locks; Office automation is "
                "not exercised",
            "tests.test_window_hygiene.OfficeSessionTests."
            "test_unconfirmed_zero_exit_is_not_success":
                "requires native POSIX fcntl locks; Office automation is "
                "not exercised",
            "tests.test_window_hygiene.OfficeSessionTests."
            "test_unknown_inventory_blocks":
                "requires native POSIX fcntl locks; Office automation is "
                "not exercised",
        }
        # v0.6.7 PR-1: POSIX anchored recovery worker (fd + fchdir child),
        # absent on win32; counterpart tests.test_p2_anchored_windows (PR-2).
        expected.update(dict.fromkeys((
            "tests.test_p2_anchored.AnchoredCase.test_anchored_worker_only_uses_relative_recovery_paths",
            "tests.test_p2_anchored.AnchoredCase.test_bait_unchanged_when_swapped_at_recovery_hooks",
            "tests.test_p2_anchored.AnchoredCase.test_child_writes_nothing_without_start_signal",
            "tests.test_p2_anchored.AnchoredCase.test_completed_recovery_is_replayed_without_writes",
            "tests.test_p2_anchored.AnchoredCase.test_eof_near_total_spends_remaining_time_then_one_reap",
            "tests.test_p2_anchored.AnchoredCase.test_failure_after_start_signal_is_indeterminate",
            "tests.test_p2_anchored.AnchoredCase.test_folder_swap_before_spawn_uses_open_fd",
            "tests.test_p2_anchored.AnchoredCase.test_identity_round_trip_and_shape",
            "tests.test_p2_anchored.AnchoredCase.test_invalid_resume_id_is_rejected_by_parent_and_child",
            "tests.test_p2_anchored.AnchoredCase.test_legacy_entry_never_spawns_anchored_worker",
            "tests.test_p2_anchored.AnchoredCase.test_open_failure_reasons_do_not_fall_back",
            "tests.test_p2_anchored.AnchoredCase.test_parent_greeting_timeout_never_writes",
            "tests.test_p2_anchored.AnchoredCase.test_reap_is_bounded_when_worker_ignores_kill",
            "tests.test_p2_anchored.AnchoredCase.test_recovers_after_worker_death_at_each_hook",
            "tests.test_p2_anchored.AnchoredCase.test_refuses_replacement_before_fd_open",
            "tests.test_p2_anchored.AnchoredCase.test_result_shape_rejects_contradictory_combinations",
            "tests.test_p2_anchored.AnchoredCase.test_resume_after_swap_at_active_publication",
            "tests.test_p2_anchored.AnchoredCase.test_worker_isolated_and_output_discarded",
            "tests.test_p2_anchored.AnchoredCase.test_worker_protocol_failures_after_greeting_are_indeterminate",
            "tests.test_p2_anchored.AnchoredCase.test_worker_timeout_kills_paused_worker",
            "tests.test_p2_anchored.AnchoredCase.test_worker_unavailable_leaves_no_files",
        ), "POSIX worker"))
        expected[
            "tests.test_p2_anchored_usbfs.FilesystemDetectionUnitTests."
            "test_live_posix_filesystem_detection_returns_canonical_value"
        ] = "real POSIX fstatfs check runs on macOS and Linux"
        self.assertEqual(53, len(expected))
        self.assertEqual(expected, self.rv.WINDOWS_ABSENT_CONDITION_SKIPS)
        for test_id, reason in expected.items():
            self.assertEqual(reason, self.rv.WINDOW_ONLY_SKILL_SKIPS[test_id])
            entry = {"test": test_id, "category": "skipped", "detail": reason}
            with mock.patch.object(sys, "platform", "win32"):
                self.assertTrue(self.rv._is_approved_skill_skip(entry), test_id)
                self.assertFalse(self.rv._is_approved_skill_skip(
                    dict(entry, detail=reason + " changed")))
                self.assertFalse(self.rv._is_approved_skill_skip(
                    dict(entry, category="failed")))
            for platform in ("linux", "darwin"):
                with self.subTest(test=test_id, platform=platform):
                    with mock.patch.object(sys, "platform", platform):
                        self.assertFalse(
                            self.rv._is_approved_skill_skip(entry), test_id)

    def test_windows_skill_tests_skip_is_approved_only_off_win32(self):
        test_id = ("test_gg_delegation.TestDelegationCommands."
                   "test_windows_pinned_directory_rename_denied_during_publish")
        reason = "Windows pinned-directory share mode"
        pin_ids = {"tests.test_p2_anchored_windows.WindowsPin." + name:
                   "native Windows filesystem" for name in (
                       "test_pin_denies_root_and_ancestor_moves_and_root_delete",
                       "test_child_quarantine_moves_preserve_identity",
                       "test_recovery_preserves_or_rekeys_workspace_lineage",
                       "test_resume_after_process_exit_at_each_stage",
                       "test_relative_root_survives_process_cwd_change",
                       "test_changed_missing_file_and_unc_roots_leave_trees_untouched",
                   )}
        pin_ids[
            "tests.test_p2_anchored_usbfs.FilesystemDetectionUnitTests."
            "test_live_windows_filesystem_detection_returns_ntfs"
        ] = "native Windows NTFS filesystem"
        self.assertEqual(dict({test_id: reason}, **pin_ids),
                         self.rv.POSIX_SKIPPED_WINDOWS_SKILL_TESTS)
        for pin_id, pin_reason in pin_ids.items():
            pin_entry = {"test": pin_id, "category": "skipped",
                         "detail": pin_reason}
            for platform, approved in (("linux", True), ("darwin", True),
                                       ("win32", False)):
                with mock.patch.object(sys, "platform", platform):
                    self.assertEqual(approved,
                                     self.rv._is_approved_skill_skip(pin_entry),
                                     (pin_id, platform))
        entry = {"test": test_id, "category": "skipped", "detail": reason}
        for platform in ("linux", "darwin"):
            with self.subTest(platform=platform):
                with mock.patch.object(sys, "platform", platform):
                    self.assertTrue(self.rv._is_approved_skill_skip(entry))
                    self.assertFalse(self.rv._is_approved_skill_skip(
                        dict(entry, test=test_id + "_extra")))
                    self.assertFalse(self.rv._is_approved_skill_skip(
                        dict(entry, detail=reason + " changed")))
                    self.assertFalse(self.rv._is_approved_skill_skip(
                        dict(entry, events=[{"type": "subtest_skip"}])))
                    self.assertFalse(self.rv._is_approved_skill_skip(
                        dict(entry, category="failed")))
        with mock.patch.object(sys, "platform", "win32"):
            self.assertFalse(self.rv._is_approved_skill_skip(entry))

    def test_unlisted_skip_with_none_reason_is_never_approved(self):
        entry = {
            "test": "tests.test_runner_contract.UnlistedNullSkip.test_skip",
            "category": "skipped",
            "detail": None,
        }
        for platform in ("win32", "linux", "darwin"):
            with self.subTest(platform=platform):
                with mock.patch.object(sys, "platform", platform):
                    self.assertFalse(self.rv._is_approved_skill_skip(entry))

    def test_skill_skip_cannot_hide_subtest_outcomes(self):
        entry = {
            "test": "test_gg_doi.LiveCall.test_real_doi",
            "category": "skipped",
            "detail": "실제 Crossref 호출 — GG_DOI_LIVE=1일 때만",
            "events": [{"type": "subtest_skip", "detail": "other input absent"}],
        }
        self.assertFalse(self.rv._is_approved_skill_skip(entry))

    # -- verdict / completion precedence (pure) ------------------------------

    def test_verdict_precedence_failure_over_incomplete(self):
        v, c = self.rv._decide_verdict(["u"], ["i"], [{}], "default")
        self.assertEqual(("unexpected_failures", 1), (v, c))

    def test_verdict_incomplete_before_scoped(self):
        v, c = self.rv._decide_verdict([], ["i"], [{}], "default")
        self.assertEqual(("incomplete", 3), (v, c))

    def test_verdict_scoped_only_in_default_with_pending(self):
        v, c = self.rv._decide_verdict([], [], [{"g": 1}], "default")
        self.assertEqual(("ok_platform_scoped", 0), (v, c))
        v2, c2 = self.rv._decide_verdict([], [], [{"g": 1}],
                                       "runtime_only")
        self.assertEqual(("ok", 0), (v2, c2))

    def test_verdict_ok_only_when_no_pending(self):
        v, c = self.rv._decide_verdict([], [], [], "default")
        self.assertEqual(("ok", 0), (v, c))

    def _clean_runtime(self):
        return {"status": "completed", "tests_run": 10,
                "unexpected_failed": 0,
                "accounting": {"errors": []}}

    def test_flags_scoped_pending_blocks_full(self):
        plat, full = self.rv._completion_flags(
            "default", "pass", True, self._clean_runtime(),
            [], [], [], [], [{"gate_id": "P2-L09-native"}])
        self.assertTrue(plat)
        self.assertFalse(full)

    def test_flags_no_pending_allows_full(self):
        plat, full = self.rv._completion_flags(
            "default", "pass", True, self._clean_runtime(),
            [], [], [], [], [])
        self.assertTrue(plat)
        self.assertTrue(full)

    def test_flags_runtime_only_never_completes(self):
        plat, full = self.rv._completion_flags(
            "runtime_only", "skipped_runtime_only", True,
            self._clean_runtime(), [], [], [], [], [])
        self.assertFalse(plat)
        self.assertFalse(full)

    def test_flags_incomplete_cause_blocks_both(self):
        plat, full = self.rv._completion_flags(
            "default", "pass", True, self._clean_runtime(),
            [], [], ["unapproved skip"], [], [])
        self.assertFalse(plat)
        self.assertFalse(full)


if __name__ == "__main__":
    unittest.main()
