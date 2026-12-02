"""PR-3b: USB (FAT32/exFAT) filesystem gate for anchored recovery and lock status."""
import ctypes
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests._harness import runtime
from tests.test_p2_recovery import _boom, _kill_recovery_caps

gg_fs = runtime("gg_fs")
gg_lock = runtime("gg_lock")
gg_winfs = runtime("gg_winfs")

REAL_IDENTITY = gg_fs.identity
REAL_OPEN_DIR = gg_fs.open_directory_nofollow
UNSUPPORTED_SAMPLES = ("fat32", "exfat", "msdos", "vfat")
ALLOWED_SAMPLES = ("unknown", "ntfs", "apfs")


def snapshot(root: Path) -> dict[Path, bytes | None]:
    return {p.relative_to(root): None if p.is_dir() else p.read_bytes() for p in root.rglob("*")}


def make_workspace(base: Path, name: str = "ws") -> Path:
    root = base / name
    root.mkdir()
    (root / "project.json").write_bytes(b'{"schema_version":2,"revision":0}')
    lock = root / gg_lock.LOCK_DIR
    lock.mkdir()
    (lock / "legacy.txt").write_bytes(b"old lock")
    return root


class FilesystemDetectionUnitTests(unittest.TestCase):
    def test_normalize_filesystem_name_maps_to_canonical_values(self) -> None:
        cases = (
            ("FAT32", "fat32"),
            ("FAT", "fat32"),
            ("FAT16", "fat32"),
            ("FAT12", "fat32"),
            ("msdos", "fat32"),
            ("vfat", "fat32"),
            (b"msdos\x00junk", "fat32"),
            ("exFAT", "exfat"),
            ("NTFS", "ntfs"),
            ("ntfs3", "ntfs"),
            ("APFS", "apfs"),
            ("HFS", "hfs"),
            ("HFS+", "hfs"),
            ("ext4", "ext4"),
            ("ext3", "ext4"),
            ("btrfs", "btrfs"),
            ("xfs", "xfs"),
            ("tmpfs", "tmpfs"),
            ("ReFS", "other"),
            ("smbfs", "other"),
            ("", "unknown"),
            ("   ", "unknown"),
            (None, "unknown"),
            (123, "unknown"),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                got = gg_fs._normalize_filesystem_name(raw)
                self.assertEqual(got, expected)
                self.assertIn(got, gg_fs._FILESYSTEM_TYPES)

    def test_darwin_statfs_layout_and_symbol_dispatch(self) -> None:
        self.assertEqual(ctypes.sizeof(gg_fs._DarwinStatFS), 2168)
        self.assertEqual(gg_fs._DarwinStatFS.f_fstypename.offset, 72)

        def make_fstatfs(name: bytes, rc: int = 0):
            def fn(_fd, ptr):
                if rc == 0:
                    ptr._obj.f_fstypename = name
                return rc
            return fn

        # Prefer fstatfs$INODE64 when present (macOS x86_64), else fstatfs (arm64).
        libc_x64 = SimpleNamespace(**{
            "fstatfs$INODE64": make_fstatfs(b"msdos"),
            "fstatfs": make_fstatfs(b"apfs"),
        })
        with patch.object(gg_fs, "sys", SimpleNamespace(platform="darwin")), \
                patch.object(gg_fs, "_get_libc", return_value=libc_x64):
            self.assertEqual(gg_fs._fd_filesystem_type(3), "fat32")

        for raw, expected in ((b"exfat", "exfat"), (b"apfs", "apfs"), (b"smbfs", "other")):
            libc_arm = SimpleNamespace(fstatfs=make_fstatfs(raw))
            with self.subTest(raw=raw), \
                    patch.object(gg_fs, "sys", SimpleNamespace(platform="darwin")), \
                    patch.object(gg_fs, "_get_libc", return_value=libc_arm):
                self.assertEqual(gg_fs._fd_filesystem_type(3), expected)

        libc_fail = SimpleNamespace(fstatfs=make_fstatfs(b"msdos", rc=-1))
        with patch.object(gg_fs, "sys", SimpleNamespace(platform="darwin")), \
                patch.object(gg_fs, "_get_libc", return_value=libc_fail):
            self.assertEqual(gg_fs._fd_filesystem_type(3), "unknown")

    def test_linux_statfs_magic_dispatch(self) -> None:
        def make_fstatfs(magic: int, rc: int = 0):
            def fn(_fd, ptr):
                if rc == 0:
                    ptr._obj.f_type = magic
                return rc
            return fn

        cases = (
            (0x4D44, "fat32"),
            (0x2011BAB0, "exfat"),
            (0x5346544E, "ntfs"),
            (0x7366746E, "ntfs"),
            (0xEF53, "ext4"),
            (0x9123683E, "btrfs"),
            (0x58465342, "xfs"),
            (0x01021994, "tmpfs"),
            (0x482B, "hfs"),
            (0x65735546, "other"),
            (0, "unknown"),
        )
        for magic, expected in cases:
            libc = SimpleNamespace(fstatfs=make_fstatfs(magic))
            with self.subTest(magic=hex(magic)), \
                    patch.object(gg_fs, "sys", SimpleNamespace(platform="linux")), \
                    patch.object(gg_fs, "_get_libc", return_value=libc):
                self.assertEqual(gg_fs._fd_filesystem_type(3), expected)

        libc_fail = SimpleNamespace(fstatfs=make_fstatfs(0x4D44, rc=-1))
        with patch.object(gg_fs, "sys", SimpleNamespace(platform="linux")), \
                patch.object(gg_fs, "_get_libc", return_value=libc_fail):
            self.assertEqual(gg_fs._fd_filesystem_type(3), "unknown")

    def test_windows_handle_filesystem_name_uses_leaf_handle(self) -> None:
        seen_handles = []

        def make_api(fs_name: str | None, ok: int = 1):
            def get_vol(handle, _vbuf, _vlen, _ser, _mcl, _flags, fsbuf, fslen):
                seen_handles.append(handle)
                if not ok:
                    return 0
                if fs_name is not None:
                    fsbuf.value = fs_name[: fslen - 1]
                return 1
            return SimpleNamespace(GetVolumeInformationByHandleW=get_vol)

        pin = SimpleNamespace(handles=[101, 202])
        for raw, expected in (("FAT32", "fat32"), ("FAT", "fat32"), ("exFAT", "exfat"), ("NTFS", "ntfs")):
            seen_handles.clear()
            with self.subTest(raw=raw), patch.object(gg_winfs, "_api", return_value=make_api(raw, ok=1)):
                self.assertEqual(gg_fs._pinned_filesystem_type(pin, winfs=gg_winfs), expected)
                self.assertEqual(seen_handles, [202])

        with patch.object(gg_winfs, "_api", return_value=make_api("FAT32", ok=0)):
            self.assertEqual(gg_fs._pinned_filesystem_type(pin, winfs=gg_winfs), "unknown")
        self.assertEqual(gg_fs._pinned_filesystem_type(SimpleNamespace(handles=[]), winfs=gg_winfs), "unknown")

    def test_windows_diagnostic_path_uses_delete_share_leaf_without_pin(self) -> None:
        fake_path = Path("C:/work/project")
        invalid_handle = ctypes.c_void_p(-1).value
        dir_calls = []
        opened = []
        queried = []
        closed = []

        def forbid_directory(*args, **kwargs):
            dir_calls.append((args, kwargs))
            raise AssertionError("diagnostic lookup opened Directory pin")

        def make_api(fs_name: str, *, handle_value=404, vol_ok: int = 1):
            def create_file(native_path, access, share, _sec, creation, flags, _tmpl):
                opened.append((native_path, access, share, creation, flags))
                return handle_value

            def get_vol(handle, _vbuf, _vlen, _ser, _mcl, _flags, fsbuf, fslen):
                queried.append(handle)
                if not vol_ok:
                    return 0
                fsbuf.value = fs_name[: fslen - 1]
                return 1

            def close_handle(handle):
                closed.append(handle)
                return 1

            return SimpleNamespace(
                CreateFileW=create_file,
                GetVolumeInformationByHandleW=get_vol,
                CloseHandle=close_handle,
            )

        for raw, expected in (("NTFS", "ntfs"), ("FAT32", "fat32"), ("exFAT", "exfat")):
            dir_calls.clear()
            opened.clear()
            queried.clear()
            closed.clear()
            with self.subTest(raw=raw), \
                    patch.object(gg_fs, "sys", SimpleNamespace(platform="win32")), \
                    patch.object(gg_winfs, "Directory", side_effect=forbid_directory), \
                    patch.object(gg_winfs, "_absolute", return_value=fake_path), \
                    patch.object(gg_winfs, "_api", return_value=make_api(raw)):
                self.assertEqual(gg_fs._path_filesystem_type(fake_path), expected)
                self.assertEqual(dir_calls, [])
                self.assertEqual(len(opened), 1)
                native_path, access, share, creation, flags = opened[0]
                self.assertEqual(native_path, gg_winfs._native(fake_path))
                self.assertEqual(access, gg_winfs._ATTR)
                self.assertTrue(share & 0x4)
                self.assertEqual(share, 7)
                self.assertEqual(creation, 3)
                self.assertEqual(flags, gg_winfs._OPEN_REPARSE | gg_winfs._BACKUP)
                self.assertEqual(queried, [404])
                self.assertEqual(closed, [404])

        # Open failure, volume query failure, and rejected paths all degrade to unknown without pins or leaks.
        for label, api, abs_patch, want_queried, want_closed in (
            ("invalid_handle", make_api("NTFS", handle_value=invalid_handle), {"return_value": fake_path}, [], []),
            ("volume_query_failed", make_api("NTFS", vol_ok=0), {"return_value": fake_path}, [404], [404]),
            ("rejected_path", make_api("NTFS"), {"side_effect": ValueError("only local drive paths are supported")}, [], []),
        ):
            dir_calls.clear()
            opened.clear()
            queried.clear()
            closed.clear()
            with self.subTest(failure=label), \
                    patch.object(gg_fs, "sys", SimpleNamespace(platform="win32")), \
                    patch.object(gg_winfs, "Directory", side_effect=forbid_directory), \
                    patch.object(gg_winfs, "_absolute", **abs_patch), \
                    patch.object(gg_winfs, "_api", return_value=api):
                self.assertEqual(gg_fs._path_filesystem_type(fake_path), "unknown")
                self.assertEqual(dir_calls, [])
                self.assertEqual(queried, want_queried)
                self.assertEqual(closed, want_closed)

    @unittest.skipUnless(
        sys.platform == "darwin" or sys.platform.startswith("linux"),
        "real POSIX fstatfs check runs on macOS and Linux",
    )
    def test_live_posix_filesystem_detection_returns_canonical_value(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gg-usbfs-live-") as tmp:
            root = Path(tmp).resolve()
            fd = gg_fs.open_directory_nofollow(root)
            try:
                detected = gg_fs._fd_filesystem_type(fd)
            finally:
                os.close(fd)
            self.assertIn(detected, gg_fs._FILESYSTEM_TYPES - {"unknown"})
            self.assertEqual(gg_lock.inspect_lock(root)["filesystem"], detected)
            self.assertEqual(gg_lock.probe_lock(root)["filesystem"], detected)

    @unittest.skipUnless(sys.platform == "win32", "native Windows NTFS filesystem")
    def test_live_windows_filesystem_detection_returns_ntfs(self) -> None:
        rename_code = (
            "import os, sys\n"
            "try:\n"
            "    os.rename(sys.argv[1], sys.argv[2])\n"
            "except OSError as error:\n"
            "    print(error.winerror)\n"
            "else:\n"
            "    print(0)\n"
        )
        with tempfile.TemporaryDirectory(prefix="gg-usbfs-win-") as tmp:
            base = Path(tmp).resolve()
            root = base / "inspect"
            root.mkdir()
            with gg_winfs.Directory(root) as pin:
                self.assertEqual(gg_fs._pinned_filesystem_type(pin), "ntfs")
            self.assertEqual(gg_fs._path_filesystem_type(root), "ntfs")
            self.assertEqual(gg_lock.inspect_lock(root)["filesystem"], "ntfs")

            def rename_in_child(src: Path, dst: Path) -> int:
                proc = subprocess.run(
                    [sys.executable, "-I", "-B", "-S", "-c", rename_code, str(src), str(dst)],
                    cwd=base, capture_output=True, text=True, timeout=30, check=True,
                )
                return int(proc.stdout.strip())

            # Synchronize rename while the diagnostic leaf handle is held open: must succeed.
            diag_root = base / "diag-target"
            diag_root.mkdir()
            renamed = base / "diag-renamed"
            rename_codes = []
            real_handle_reader = gg_winfs._handle_filesystem_name

            def read_while_renaming(handle):
                rename_codes.append(rename_in_child(diag_root, renamed))
                return real_handle_reader(handle)

            with patch.object(gg_winfs, "_handle_filesystem_name", side_effect=read_while_renaming):
                self.assertEqual(gg_fs._path_filesystem_type(diag_root), "ntfs")
            self.assertEqual(rename_codes, [0])
            self.assertFalse(diag_root.exists())
            self.assertTrue(renamed.is_dir())

            # On the same folder, an approval Directory pin must still deny rename.
            blocked_dst = base / "diag-blocked"
            with gg_winfs.Directory(renamed) as pin:
                self.assertEqual(gg_fs._pinned_filesystem_type(pin), "ntfs")
                self.assertIn(rename_in_child(renamed, blocked_dst), (5, 32))
            self.assertTrue(renamed.is_dir())
            self.assertFalse(blocked_dst.exists())


class AnchoredFilesystemGateTests(unittest.TestCase):
    transports = ("posix", "windows-pin") if (
        sys.platform == "darwin" or sys.platform.startswith("linux")
    ) else ("windows-pin",)

    @contextmanager
    def _workspace_identities(self, transport: str, root: Path):
        def workspace_identity(path: Path, *, kind: str):
            actual = REAL_IDENTITY(path, kind=kind)
            if kind == "directory" and Path(path) == root:
                return dict(actual, platform="win32")
            return actual

        boundary = (patch.object(gg_fs, "identity", side_effect=workspace_identity)
                    if transport == "windows-pin" else nullcontext())
        with boundary:
            yield

    def _run_anchored(
        self,
        root: Path,
        transport: str,
        fs_result,
        *,
        resume_id: str | None = None,
        forbid_work: bool = False,
    ):
        expected = gg_fs.identity(root, kind="directory")
        observed_targets: list[object] = []

        def fake_reader(target):
            observed_targets.append(target)
            if isinstance(fs_result, BaseException):
                raise fs_result
            return fs_result

        with ExitStack() as boundary:
            # Anchored gating must inspect the opened fd or pin, never re-resolve by path.
            boundary.enter_context(
                patch.object(gg_fs, "_path_filesystem_type", side_effect=AssertionError("path lookup used"))
            )
            if transport == "windows-pin":
                pin = SimpleNamespace(path=root, handles=[701])
                fake_winfs = SimpleNamespace(
                    supported=lambda: True,
                    Directory=lambda _path: nullcontext(pin),
                    pinned_identity=lambda directory: gg_fs.identity(directory.path, kind="directory"),
                    _pinned_filesystem_name=fake_reader,
                )
                boundary.enter_context(patch.object(gg_lock, "sys", SimpleNamespace(platform="win32")))
                boundary.enter_context(patch.object(gg_lock, "gg_winfs", fake_winfs))
                if forbid_work:
                    boundary.enter_context(
                        patch.object(gg_lock, "_recovery_new", side_effect=AssertionError("must not start recovery"))
                    )
                    boundary.enter_context(
                        patch.object(gg_lock, "_recovery_resume", side_effect=AssertionError("must not resume"))
                    )
                else:
                    # Release the fake win32 platform patch once anchored preflight passes.
                    boundary.enter_context(patch.object(gg_lock, "_FAULT", lambda _: boundary.close()))
                if fs_result in ("msdos", "vfat"):
                    # Also exercise raw unnormalized values returned directly by a stubbed gate reader.
                    boundary.enter_context(patch.object(gg_fs, "_pinned_filesystem_type", side_effect=lambda d, **kw: fake_reader(d)))
                result = gg_lock._upgrade_offline_anchored(
                    root, offline_confirmed=True, expected_identity=expected, resume_id=resume_id,
                )
                self.assertEqual(observed_targets, [pin])
                return result

            opened_fds: list[int] = []

            def track_open(path):
                fd = REAL_OPEN_DIR(path)
                opened_fds.append(fd)
                return fd

            boundary.enter_context(patch.object(gg_fs, "open_directory_nofollow", side_effect=track_open))
            boundary.enter_context(patch.object(gg_fs, "_fd_filesystem_type", side_effect=fake_reader))
            if forbid_work:
                boundary.enter_context(
                    patch.object(gg_lock.subprocess, "Popen", side_effect=AssertionError("must not spawn child"))
                )
            result = gg_lock._upgrade_offline_anchored(
                root, offline_confirmed=True, expected_identity=expected, resume_id=resume_id,
            )
            self.assertEqual(len(opened_fds), 1)
            self.assertEqual(observed_targets, opened_fds)
            return result

    def test_unsupported_filesystems_block_before_any_write_or_child(self) -> None:
        for transport in self.transports:
            for fs_name in UNSUPPORTED_SAMPLES:
                with self.subTest(transport=transport, fs=fs_name), tempfile.TemporaryDirectory() as tmp:
                    root = make_workspace(Path(tmp).resolve())
                    before = snapshot(root)
                    with self._workspace_identities(transport, root):
                        result = self._run_anchored(root, transport, fs_name, forbid_work=True)
                    self.assertEqual(
                        (result["status"], result["commit_state"], result["reason"]),
                        ("blocked", "not_committed", "unsupported_filesystem"),
                    )
                    self.assertEqual(snapshot(root), before)
                    self.assertFalse((root / gg_lock.RECOVERY_DIR).exists())
                    self.assertFalse((root / gg_lock.ACTIVE_NAME).exists())

    def test_unsupported_filesystems_block_anchored_resume_without_writes(self) -> None:
        for transport in self.transports:
            for fs_name in UNSUPPORTED_SAMPLES:
                with self.subTest(transport=transport, fs=fs_name), tempfile.TemporaryDirectory() as tmp:
                    root = make_workspace(Path(tmp).resolve())
                    with self._workspace_identities(transport, root):
                        with patch.object(gg_lock, "_FAULT", _boom("after_active")):
                            with self.assertRaisesRegex(RuntimeError, "fault:after_active"):
                                gg_lock.upgrade_offline(root, offline_confirmed=True)
                        rid = json.loads((root / gg_lock.ACTIVE_NAME).read_bytes())["recovery_id"]
                        before = snapshot(root)
                        try:
                            result = self._run_anchored(
                                root, transport, fs_name, resume_id=rid, forbid_work=True,
                            )
                        finally:
                            _kill_recovery_caps()
                    self.assertEqual(
                        (result["status"], result["commit_state"], result["reason"]),
                        ("blocked", "not_committed", "unsupported_filesystem"),
                    )
                    self.assertEqual(result["recovery_id"], rid)
                    self.assertEqual(snapshot(root), before)

    def test_allowed_and_unknown_filesystems_complete_normally(self) -> None:
        for transport in self.transports:
            for fs_name in ALLOWED_SAMPLES:
                with self.subTest(transport=transport, fs=fs_name), tempfile.TemporaryDirectory() as tmp:
                    root = make_workspace(Path(tmp).resolve())
                    with self._workspace_identities(transport, root):
                        try:
                            result = self._run_anchored(root, transport, fs_name)
                        finally:
                            _kill_recovery_caps()
                    self.assertEqual(
                        (result["status"], result["commit_state"], result["reason"]),
                        ("completed", "committed", None),
                        result,
                    )
                    self.assertFalse((root / gg_lock.ACTIVE_NAME).exists())
                    self.assertEqual(gg_lock.inspect_lock(root)["structure"], "ready")

    def test_windows_reader_failure_degrades_to_unknown_and_allows_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = make_workspace(Path(tmp).resolve())
            with self._workspace_identities("windows-pin", root):
                try:
                    result = self._run_anchored(root, "windows-pin", OSError("volume query failed"))
                finally:
                    _kill_recovery_caps()
            self.assertEqual(
                (result["status"], result["commit_state"], result["reason"]),
                ("completed", "committed", None),
                result,
            )

    def test_none_path_ignores_fat32_and_completes_normally(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = make_workspace(Path(tmp).resolve())
            with patch.object(gg_fs, "_fd_filesystem_type", return_value="fat32"), \
                    patch.object(gg_fs, "_pinned_filesystem_type", return_value="fat32"), \
                    patch.object(gg_fs, "_path_filesystem_type", return_value="fat32"):
                result = gg_lock.upgrade_offline(root, offline_confirmed=True)
            self.assertEqual(
                (result["status"], result["commit_state"], result["reason"]),
                ("completed", "committed", None),
                result,
            )
            self.assertFalse((root / gg_lock.ACTIVE_NAME).exists())

    def test_inspect_and_probe_lock_report_filesystem_field(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for fs_name in ("fat32", "exfat", "ntfs", "apfs", "unknown"):
                with self.subTest(phase="absent", fs=fs_name), \
                        patch.object(gg_fs, "_path_filesystem_type", return_value=fs_name):
                    self.assertEqual(gg_lock.inspect_lock(root)["filesystem"], fs_name)
                    self.assertEqual(gg_lock.probe_lock(root)["filesystem"], fs_name)

            gg_lock.install_new(root)
            for fs_name in ("fat32", "ntfs", "apfs", "unknown"):
                with self.subTest(phase="ready", fs=fs_name), \
                        patch.object(gg_fs, "_path_filesystem_type", return_value=fs_name):
                    inspected = gg_lock.inspect_lock(root)
                    probed = gg_lock.probe_lock(root)
                    cleaned = gg_lock.cleanup_owner(root)
                    self.assertEqual(inspected["structure"], "ready")
                    self.assertEqual(inspected["filesystem"], fs_name)
                    self.assertEqual(probed["lock_state"], "free")
                    self.assertEqual(probed["filesystem"], fs_name)
                    self.assertEqual(cleaned["filesystem"], fs_name)


if __name__ == "__main__":
    unittest.main()
