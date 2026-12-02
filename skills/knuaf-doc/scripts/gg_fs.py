"""P2 lane B — low-level filesystem primitives.

Import direction: gg_fs <- gg_lock <- gg_publication <- gg_core <- gg.py.
This module imports nothing from the product.  It provides:

- canonical JSON receipt bytes (new receipts only; existing
  project/history/request/fingerprint hashes keep the old core.digest
  serialization and are never re-serialized here);
- no-follow file/directory identity based on real stat data;
- no-replace rename for regular files and completed directories;
- publish-bytes via exclusive temp + fsync + no-replace rename;
- sanitized filesystem error details (reason/code/operation/path only).

Anything the platform cannot prove (stable identity, atomic no-replace
rename) fails closed instead of falling back to
path/size/mtime heuristics or exists()+rename. Windows directory fsync is
explicitly unsupported; visibility results carry durability_notes separately.
Calling fsync_dir itself still raises FsError.
"""

import ctypes
import errno
import hashlib
import json
import os
import stat
import sys
import uuid
from pathlib import Path
from contextlib import ExitStack

import gg_winfs

__all__ = [
    "FsError",
    "canonical_json_bytes",
    "validate_relative_path",
    "identity",
    "fd_identity",
    "same_identity",
    "assert_identity",
    "sha256_bytes",
    "file_sha256",
    "read_bytes",
    "fsync_dir",
    "mkdir_directory",
    "unlink_file",
    "rename_noreplace",
    "publish_bytes_noreplace",
    "FsWriteResult",
]

_RENAME_EXCL = 0x00000004  # macOS renameatx_np
_RENAME_NOREPLACE = 0x00000001  # Linux renameat2
_AT_FDCWD = -2 if sys.platform == "darwin" else -100


class FsError(OSError):
    """Filesystem failure with sanitized detail.

    Only reason/code/operation/path are exposed — no environment
    variables, credentials, or document contents.
    """

    def __init__(self, reason, *, code=None, operation=None, path=None):
        super().__init__(reason)
        self.reason = reason
        self.detail = {
            "reason": reason,
            "code": code,
            "operation": operation,
            "path": str(path) if path is not None else None,
        }


def FsWriteResult(
    state,
    reason,
    path,
    identity_value=None,
    sha256=None,
    preserved_paths=None,
    cleanup_errors=None,
):
    result = {
        "state": state,
        "reason": reason,
        "path": str(path),
        "identity": identity_value,
        "sha256": sha256,
        "preserved_paths": list(preserved_paths or []),
        "cleanup_errors": list(cleanup_errors or []),
    }
    if sys.platform == "win32":
        result["durability_notes"] = [{"reason": "dir_fsync_unsupported",
                                       "operation": "fsync_dir"}]
    return result


def _check_json_keys(value):
    if isinstance(value, dict):
        for key, sub in value.items():
            if not isinstance(key, str):
                raise ValueError("receipt JSON object keys must be strings")
            _check_json_keys(sub)
    elif isinstance(value, (list, tuple)):
        for sub in value:
            _check_json_keys(sub)


def canonical_json_bytes(value):
    """New-receipt serialization: UTF-8, ensure_ascii=False, sort_keys,
    separators=(",", ":"), allow_nan=False, exactly one final LF."""
    _check_json_keys(value)
    text = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return (text + "\n").encode("utf-8")


def validate_relative_path(value):
    """Root-relative '/'-separated path. Rejects absolute paths, empty
    components, '.', '..', NUL, Windows drive and UNC forms."""
    if not isinstance(value, str) or not value:
        raise ValueError("relative path must be a nonempty string")
    if "\x00" in value:
        raise ValueError("relative path contains NUL")
    if value.startswith("/") or value.startswith("//"):
        raise ValueError("relative path must not be absolute/UNC")
    parts = value.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise ValueError("relative path has empty/dot component")
        if len(part) >= 2 and part[1] == ":" and part[0].isalpha():
            raise ValueError("relative path contains a Windows drive")
    return value


_WIN32_DEVICE_MASK = 0xFFFFFFFF


def _comparable_device(device, platform):
    """Volume id as wide as the narrowest identity source reports it.

    On Windows the handle API yields BY_HANDLE_FILE_INFORMATION's 32-bit
    dwVolumeSerialNumber, while os.stat from Python 3.12 on reports a
    64-bit st_dev (volume serial plus HighPart).  Both describe the same
    volume, so comparing the raw values marks one file as two; truncating
    the stat side to the low 32 bits makes name-based and handle-based
    identity agree on every Python version, at exactly the precision the
    handle source can offer.  Other platforms report one width already.
    """
    if platform == "win32":
        return device & _WIN32_DEVICE_MASK
    return device


def _identity_from_stat(st, kind, path):
    if kind == "file":
        if not stat.S_ISREG(st.st_mode):
            raise FsError(
                "not_regular_file", code="kind", operation="identity", path=path
            )
    elif kind == "directory":
        if not stat.S_ISDIR(st.st_mode):
            raise FsError(
                "not_directory", code="kind", operation="identity", path=path
            )
    else:
        raise ValueError("kind must be 'file' or 'directory'")
    inode = getattr(st, "st_ino", 0)
    if sys.platform == "win32" and not inode:
        raise FsError(
            "identity_unavailable",
            code="unsupported_identity",
            operation="identity",
            path=path,
        )
    return {
        "platform": sys.platform,
        "kind": kind,
        "device": _comparable_device(st.st_dev, sys.platform),
        "inode": inode,
    }


def identity(path, *, kind):
    """Real no-follow identity of an existing file or directory."""
    path = Path(path)
    if sys.platform == "win32":
        try:
            return gg_winfs.identity(path, kind)
        except FileNotFoundError as error:
            raise FsError("stat_failed", code=errno.ENOENT,
                          operation="identity", path=path) from error
        except (OSError, ValueError) as error:
            raise FsError(
                getattr(error, "reason", "windows_identity_failed"),
                code=getattr(error, "winerror", None),
                operation="identity", path=path) from error
    try:
        st = os.lstat(path)
    except OSError as error:
        raise FsError(
            "stat_failed", code=error.errno, operation="identity", path=path
        )
    if stat.S_ISLNK(st.st_mode):
        raise FsError(
            "symlink_reparse", code="symlink", operation="identity", path=path
        )
    return _identity_from_stat(st, kind, path)


def fd_identity(fd, *, kind):
    if sys.platform == "win32":
        try:
            return gg_winfs.fd_identity(fd, kind)
        except OSError as error:
            raise FsError(
                getattr(error, "reason", "windows_identity_failed"),
                code=getattr(error, "winerror", None),
                operation="fd_identity", path=None) from error
    try:
        st = os.fstat(fd)
    except OSError as error:
        raise FsError(
            "stat_failed", code=error.errno, operation="fd_identity", path=None
        )
    return _identity_from_stat(st, kind, "fd:%d" % fd)


def read_pipe(fd: int, limit: int) -> bytes:
    """Read at most ``limit`` bytes from a pipe the caller owns (b"" = EOF).

    Raw byte reads live here, not in gg_lock: gg_lock never reads file or
    guard bytes itself (tests.test_p2_windows guards that by source)."""
    return os.read(fd, limit)


def open_directory_nofollow(path: str | os.PathLike[str]) -> int:
    """Open a POSIX directory for anchoring; the caller owns the fd."""
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    except AttributeError as error:
        raise FsError("anchor_unavailable", operation="open_directory", path=path) from error
    try:
        return os.open(path, flags)
    except OSError as error:
        reason = "stat_failed"
        if error.errno == errno.ENOTDIR:
            # Linux reports ENOTDIR for O_DIRECTORY | O_NOFOLLOW on a link.
            # This lookup only classifies a failed open, never authorizes one.
            try:
                if stat.S_ISLNK(os.lstat(path).st_mode):
                    reason = "symlink_reparse"
            except OSError as lookup_error:
                if lookup_error.errno not in (errno.ENOENT, errno.ENOTDIR):
                    raise FsError(reason, code=lookup_error.errno,
                                  operation="open_directory", path=path) from lookup_error
        elif error.errno == errno.ELOOP:
            reason = "symlink_reparse"
        raise FsError(reason, code=error.errno, operation="open_directory", path=path) from error


def same_identity(a, b):
    return (
        isinstance(a, dict)
        and isinstance(b, dict)
        and a.get("platform") == b.get("platform")
        and a.get("kind") == b.get("kind")
        and a.get("device") == b.get("device")
        and a.get("inode") == b.get("inode")
    )


def assert_identity(path, expected):
    got = identity(path, kind=expected["kind"])
    if not same_identity(got, expected):
        raise FsError(
            "identity_mismatch", code="identity", operation="assert_identity",
            path=path,
        )
    return None


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _open_nofollow(path, flags, mode=0o600):
    if sys.platform == "win32":
        return gg_winfs.open_file(path, flags)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    return os.open(str(path), flags, mode)


def read_bytes(path):
    """Read a regular file without following symlinks.
    Returns (bytes, identity)."""
    path = Path(path)
    fd = _open_nofollow(path, os.O_RDONLY)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise FsError(
                "not_regular_file", code="kind", operation="read", path=path
            )
        ident = fd_identity(fd, kind="file")
        chunks = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks), ident
    finally:
        os.close(fd)


def file_sha256(path):
    data, _ident = read_bytes(path)
    return sha256_bytes(data)


def fsync_dir(path):
    """Best-effort directory fsync. Unsupported platforms raise FsError
    instead of silently claiming durability."""
    path = Path(path)
    if sys.platform == "win32":
        raise FsError(
            "dir_fsync_unsupported",
            code="unsupported",
            operation="fsync_dir",
            path=path,
        )
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(
        os, "O_NOFOLLOW", 0
    )
    fd = os.open(str(path), flags)
    try:
        os.fsync(fd)
    except OSError as error:
        raise FsError(
            "dir_fsync_failed",
            code=error.errno,
            operation="fsync_dir",
            path=path,
        )
    finally:
        os.close(fd)


def mkdir_directory(path):
    path = Path(path)
    if sys.platform == "win32":
        path = gg_winfs._absolute(path)  # validate final component before mkdir
        with gg_winfs.Directory(path.parent):
            os.mkdir(str(path))
            return identity(path, kind="directory")
    try:
        os.mkdir(str(path))
    except OSError as error:
        raise FsError(
            "mkdir_failed", code=error.errno, operation="mkdir", path=path
        )
    return identity(path, kind="directory")


def unlink_file(path, *, expected_identity=None):
    """Unlink a non-directory entry; never removes directories and never
    follows the final component. If expected_identity is given it must
    match before removal."""
    path = Path(path)
    if sys.platform == "win32":
        return gg_winfs.unlink_file(path, expected_identity=expected_identity)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise FsError(
            "missing", code=errno.ENOENT, operation="unlink", path=path
        )
    if stat.S_ISDIR(st.st_mode):
        raise FsError(
            "is_directory", code="kind", operation="unlink", path=path
        )
    if expected_identity is not None:
        got = _identity_from_stat(st, expected_identity["kind"], path)
        if not same_identity(got, expected_identity):
            raise FsError(
                "identity_mismatch",
                code="identity",
                operation="unlink",
                path=path,
            )
    os.unlink(str(path))


_libc = None


def _get_libc():
    global _libc
    if _libc is None:
        _libc = ctypes.CDLL(None, use_errno=True)
    return _libc


def _os_rename_noreplace(src, dst):
    """Atomic rename that fails when dst exists. No exists()+rename,
    os.replace, shutil.move or copy/delete fallback."""
    src_b = os.fsencode(str(src))
    dst_b = os.fsencode(str(dst))
    if sys.platform == "darwin":
        libc = _get_libc()
        fn = getattr(libc, "renameatx_np", None)
        if fn is None:
            raise FsError(
                "unsupported_no_replace",
                code="symbol_missing",
                operation="rename_noreplace",
                path=dst,
            )
        fn.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        fn.restype = ctypes.c_int
        rc = fn(_AT_FDCWD, src_b, _AT_FDCWD, dst_b, _RENAME_EXCL)
        if rc:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), str(dst))
        return
    if sys.platform.startswith("linux"):
        libc = _get_libc()
        fn = getattr(libc, "renameat2", None)
        if fn is None:
            raise FsError(
                "unsupported_no_replace",
                code="symbol_missing",
                operation="rename_noreplace",
                path=dst,
            )
        fn.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        fn.restype = ctypes.c_int
        rc = fn(_AT_FDCWD, src_b, _AT_FDCWD, dst_b, _RENAME_NOREPLACE)
        if rc:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), str(dst))
        return
    if sys.platform == "win32":
        # Documented contract: os.rename on Windows always fails when
        # dst exists (FileExistsError) — that is the no-replace path.
        os.rename(str(src), str(dst))
        return
    raise FsError(
        "unsupported_no_replace",
        code="platform",
        operation="rename_noreplace",
        path=dst,
    )


def _post_rename_state(src, dst, source_identity, error):
    """After a rename call raised, determine the real outcome instead of
    guessing from the exception name alone."""
    preserved = [str(src), str(dst)]
    try:
        got = identity(dst, kind=source_identity["kind"])
        if same_identity(got, source_identity):
            return FsWriteResult(
                "installed",
                "rename_error_but_target_verified",
                dst,
                identity_value=got,
                cleanup_errors=[
                    {
                        "reason": "ambiguous_rename_error",
                        "code": getattr(error, "errno", None),
                        "operation": "rename_noreplace",
                        "path": str(dst),
                    }
                ],
            )
        return FsWriteResult(
            "not_installed", "destination_exists", dst,
            preserved_paths=preserved,
        )
    except FsError:
        pass
    try:
        assert_identity(src, source_identity)
        return FsWriteResult(
            "not_installed",
            "rename_failed",
            dst,
            preserved_paths=preserved,
            cleanup_errors=[
                {
                    "reason": "rename_os_error",
                    "code": getattr(error, "errno", None),
                    "operation": "rename_noreplace",
                    "path": str(dst),
                }
            ],
        )
    except FsError:
        return FsWriteResult(
            "unknown", "post_rename_state_unverifiable", dst,
            preserved_paths=preserved,
            cleanup_errors=[
                {
                    "reason": "rename_os_error",
                    "code": getattr(error, "errno", None),
                    "operation": "rename_noreplace",
                    "path": str(dst),
                }
            ],
        )


def rename_noreplace(src, dst, *, source_identity, source_parent_identity,
                     destination_parent_identity):
    kwargs = dict(source_identity=source_identity,
                  source_parent_identity=source_parent_identity,
                  destination_parent_identity=destination_parent_identity)
    if sys.platform != "win32":
        return _rename_noreplace(src, dst, **kwargs)
    with ExitStack() as stack:
        try:
            src, dst = gg_winfs._absolute(src), gg_winfs._absolute(dst)
            stack.enter_context(gg_winfs.Directory(Path(src).parent))
            stack.enter_context(gg_winfs.Directory(Path(dst).parent))
        except (OSError, ValueError):
            return FsWriteResult("not_installed", "windows_parent_check_failed", dst,
                                 preserved_paths=[str(src), str(dst)])
        if source_identity.get("kind") == "directory":
            # Caller retains its registered, byte-locked guard. Our parent
            # pin chains must not survive the owned directory rename.
            stack.close()
            result = _rename_noreplace(src, dst, **kwargs)
            try:
                assert_identity(src.parent, source_parent_identity)
                assert_identity(dst.parent, destination_parent_identity)
                if result["state"] == "not_installed":
                    assert_identity(src, source_identity)
            except (FsError, OSError) as error:
                return FsWriteResult(
                    "unknown", "directory_rename_postcheck_failed", dst,
                    preserved_paths=[str(src), str(dst)],
                    cleanup_errors=list(result.get("cleanup_errors") or []) + [{
                        "reason": getattr(error, "reason", "identity_check_failed"),
                        "operation": "directory_rename_postcheck",
                    }],
                )
            return result
        return _rename_noreplace(src, dst, **kwargs)


def _rename_noreplace(
    src,
    dst,
    *,
    source_identity,
    source_parent_identity,
    destination_parent_identity,
):
    """Rename a regular file or a completed directory without replacing
    an existing destination. Returns FsWriteResult."""
    src = Path(src)
    dst = Path(dst)
    preserved = [str(src), str(dst)]
    kind = source_identity.get("kind")
    if kind not in ("file", "directory"):
        raise ValueError("source_identity kind must be file or directory")
    for check, expected in (
        (src, source_identity),
        (src.parent, source_parent_identity),
        (dst.parent, destination_parent_identity),
    ):
        try:
            assert_identity(check, expected)
        except (FsError, OSError) as error:
            reason = getattr(error, "reason", "identity_check_failed")
            return FsWriteResult(
                "not_installed", reason, dst, preserved_paths=preserved
            )
    if os.lstat(str(src)).st_dev != os.lstat(str(dst.parent)).st_dev:
        return FsWriteResult(
            "not_installed", "cross_filesystem", dst, preserved_paths=preserved
        )
    rename_diagnostics = []
    try:
        try:
            _os_rename_noreplace(src, dst)
        except OSError as error:
            if not (sys.platform == "win32" and kind == "directory"
                    and getattr(error, "winerror", None) in (5, 32)):
                raise
            rename_diagnostics.append({"reason": "os_error", "operation": "os_rename",
                                       "code": error.errno,
                                       "winerror": error.winerror})
            gg_winfs.rename_directory_noreplace(src, dst, source_identity=source_identity)
    except FsError as error:
        return FsWriteResult(
            "not_installed", error.reason, dst, preserved_paths=preserved
        )
    except OSError as error:
        code = error.errno
        if sys.platform == "win32":
            rename_diagnostics.append({"reason": "os_error", "operation": "rename_noreplace",
                                       "code": code,
                                       "winerror": getattr(error, "winerror", None)})
        if code in (errno.EEXIST, errno.ENOTEMPTY):
            return FsWriteResult(
                "not_installed", "destination_exists", dst,
                preserved_paths=preserved,
            )
        if code == errno.EXDEV:
            return FsWriteResult(
                "not_installed", "cross_filesystem", dst,
                preserved_paths=preserved,
            )
        if code in (errno.EACCES, errno.EPERM):
            return FsWriteResult(
                "not_installed", "permission_denied", dst,
                preserved_paths=preserved,
                cleanup_errors=rename_diagnostics,
            )
        if code in (
            errno.ENOSYS,
            errno.EINVAL,
            getattr(errno, "EOPNOTSUPP", errno.ENOSYS),
        ):
            return FsWriteResult(
                "not_installed", "unsupported_no_replace", dst,
                preserved_paths=preserved,
            )
        return _post_rename_state(src, dst, source_identity, error)
    try:
        got = identity(dst, kind=kind)
    except FsError:
        return FsWriteResult(
            "unknown", "post_rename_unverifiable", dst,
            preserved_paths=preserved,
        )
    if not same_identity(got, source_identity):
        return FsWriteResult(
            "unknown", "identity_mismatch_after_rename", dst,
            identity_value=got, preserved_paths=preserved,
        )
    digest = None
    cleanup_errors = []
    if kind == "file":
        digest = file_sha256(dst)
    try:
        fsync_dir(dst.parent)
    except FsError as error:
        # An unsupported directory flush is a platform guarantee limit,
        # not pending owner/temp cleanup. Keep real I/O failures visible.
        if not (sys.platform == "win32" and error.reason == "dir_fsync_unsupported"):
            cleanup_errors.append(error.detail)
    result = FsWriteResult(
        "installed",
        None,
        dst,
        identity_value=got,
        sha256=digest,
        cleanup_errors=cleanup_errors,
    )
    if rename_diagnostics:
        result["rename_diagnostics"] = rename_diagnostics
    return result


def publish_bytes_noreplace(path, data, *, parent_identity, existing_sha256=None):
    kwargs = dict(parent_identity=parent_identity, existing_sha256=existing_sha256)
    if sys.platform != "win32":
        return _publish_bytes_noreplace(path, data, **kwargs)
    try:
        path = gg_winfs._absolute(path)  # reject aliases before creating any temp
        directory = gg_winfs.Directory(Path(path).parent)
    except (OSError, ValueError):
        return FsWriteResult("not_installed", "windows_parent_check_failed", path,
                             preserved_paths=[str(path)])
    with directory:
        return _publish_bytes_noreplace(path, data, **kwargs)


def _publish_bytes_noreplace(path, data, *, parent_identity, existing_sha256=None):
    """Publish bytes to a path that must not already hold foreign content:
    exclusive temp in the same parent -> fsync -> no-replace rename ->
    post-verify. Returns FsWriteResult."""
    path = Path(path)
    parent = path.parent
    try:
        assert_identity(parent, parent_identity)
    except (FsError, OSError) as error:
        return FsWriteResult(
            "not_installed",
            getattr(error, "reason", "parent_identity_check_failed"),
            path,
            preserved_paths=[str(path)],
        )
    try:
        st = os.lstat(str(path))
    except FileNotFoundError:
        st = None
    except OSError as error:
        return FsWriteResult(
            "not_installed", "stat_failed", path,
            preserved_paths=[str(path)],
        )
    want_sha = sha256_bytes(data)
    if st is not None:
        if not stat.S_ISREG(st.st_mode):
            return FsWriteResult(
                "not_installed", "destination_not_regular", path,
                preserved_paths=[str(path)],
            )
        if existing_sha256 is None:
            return FsWriteResult(
                "not_installed", "destination_exists", path,
                preserved_paths=[str(path)],
            )
        have = file_sha256(path)
        if have == existing_sha256 and want_sha == existing_sha256:
            ident = identity(path, kind="file")
            return FsWriteResult(
                "installed", "already_present", path,
                identity_value=ident, sha256=have,
            )
        return FsWriteResult(
            "not_installed", "destination_hash_mismatch", path,
            preserved_paths=[str(path)],
        )
    temp = parent / (".%s.%s.tmp" % (path.name, uuid.uuid4().hex))
    fd = None
    try:
        fd = _open_nofollow(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    except OSError as error:
        return FsWriteResult(
            "not_installed", "temp_create_failed", path,
            preserved_paths=[str(path)],
            cleanup_errors=[
                {
                    "reason": "temp_create_os_error",
                    "code": error.errno,
                    "operation": "temp_create",
                    "path": str(temp),
                }
            ],
        )
    temp_identity = None
    try:
        st = os.fstat(fd)
        temp_identity = fd_identity(fd, kind="file")
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    except (OSError, FsError) as error:
        if fd is not None:
            os.close(fd)
            fd = None
        return FsWriteResult(
            "not_installed", "temp_write_failed", path,
            preserved_paths=[str(temp), str(path)],
            cleanup_errors=[
                {
                    "reason": getattr(error, "reason", "temp_write_os_error"),
                    "code": getattr(error, "errno", None),
                    "operation": "temp_write",
                    "path": str(temp),
                }
            ],
        )
    finally:
        if fd is not None:
            os.close(fd)
    result = rename_noreplace(
        temp,
        path,
        source_identity=temp_identity,
        source_parent_identity=parent_identity,
        destination_parent_identity=parent_identity,
    )
    if result["state"] == "installed" and result["sha256"] != want_sha:
        result["state"] = "unknown"
        result["reason"] = "post_publish_hash_mismatch"
    if result["state"] != "installed":
        try:
            os.lstat(str(temp))
            result["preserved_paths"].append(str(temp))
        except FileNotFoundError:
            pass
    return result


_FILESYSTEM_TYPES = frozenset({
    "fat32", "exfat", "ntfs", "apfs", "hfs",
    "ext4", "btrfs", "xfs", "tmpfs", "other", "unknown",
})
_FILESYSTEM_ALIASES = {
    "fat": "fat32", "fat12": "fat32", "fat16": "fat32", "fat32": "fat32",
    "msdos": "fat32", "vfat": "fat32", "exfat": "exfat",
    "ntfs": "ntfs", "ntfs3": "ntfs", "apfs": "apfs",
    "hfs": "hfs", "hfs+": "hfs", "hfsplus": "hfs",
    "ext2": "ext4", "ext3": "ext4", "ext4": "ext4",
    "btrfs": "btrfs", "xfs": "xfs", "tmpfs": "tmpfs",
}
_LINUX_FS_MAGIC = {
    0x4D44: "fat32", 0x2011BAB0: "exfat", 0x5346544E: "ntfs", 0x7366746E: "ntfs",
    0xEF53: "ext4", 0x9123683E: "btrfs", 0x58465342: "xfs", 0x01021994: "tmpfs",
    0x4244: "hfs", 0x482B: "hfs", 0x4858: "hfs",
}


class _DarwinStatFS(ctypes.Structure):
    # Matches __DARWIN_STRUCT_STATFS64 in <sys/mount.h> (sizeof == 2168).
    _fields_ = [
        ("f_bsize", ctypes.c_uint32), ("f_iosize", ctypes.c_int32),
        ("f_blocks", ctypes.c_uint64), ("f_bfree", ctypes.c_uint64),
        ("f_bavail", ctypes.c_uint64), ("f_files", ctypes.c_uint64),
        ("f_ffree", ctypes.c_uint64), ("f_fsid", ctypes.c_int32 * 2),
        ("f_owner", ctypes.c_uint32), ("f_type", ctypes.c_uint32),
        ("f_flags", ctypes.c_uint32), ("f_fssubtype", ctypes.c_uint32),
        ("f_fstypename", ctypes.c_char * 16), ("f_mntonname", ctypes.c_char * 1024),
        ("f_mntfromname", ctypes.c_char * 1024), ("f_flags_ext", ctypes.c_uint32),
        ("f_reserved", ctypes.c_uint32 * 7),
    ]


class _LinuxStatFS(ctypes.Structure):
    # f_type is the leading __fsword_t field across Linux architectures.
    _fields_ = [("f_type", ctypes.c_long), ("_pad", ctypes.c_byte * 512)]


def _normalize_filesystem_name(raw) -> str:
    if isinstance(raw, bytes):
        raw = raw.split(b"\x00", 1)[0].decode("ascii", errors="ignore")
    if not isinstance(raw, str):
        return "unknown"
    name = raw.strip().lower()
    return _FILESYSTEM_ALIASES.get(name, "other") if name else "unknown"


def _fd_filesystem_type(fd: int) -> str:
    """Return a canonical lowercase filesystem name for an open POSIX fd."""
    if type(fd) is not int or fd < 0:
        return "unknown"
    try:
        libc = _get_libc()
        if sys.platform == "darwin":
            fn = getattr(libc, "fstatfs$INODE64", None) or getattr(libc, "fstatfs", None)
            if fn is None:
                return "unknown"
            fn.argtypes = [ctypes.c_int, ctypes.POINTER(_DarwinStatFS)]
            fn.restype = ctypes.c_int
            buf = _DarwinStatFS()
            return _normalize_filesystem_name(buf.f_fstypename) if fn(fd, ctypes.byref(buf)) == 0 else "unknown"
        if sys.platform.startswith("linux"):
            fn = getattr(libc, "fstatfs", None)
            if fn is None:
                return "unknown"
            fn.argtypes = [ctypes.c_int, ctypes.POINTER(_LinuxStatFS)]
            fn.restype = ctypes.c_int
            buf = _LinuxStatFS()
            if fn(fd, ctypes.byref(buf)) != 0:
                return "unknown"
            magic = buf.f_type & 0xFFFFFFFF
            return _LINUX_FS_MAGIC.get(magic, "other") if magic else "unknown"
    except (OSError, AttributeError, ValueError, TypeError, ctypes.ArgumentError):
        return "unknown"
    return "unknown"


def _pinned_filesystem_type(directory, *, winfs=None) -> str:
    """Return a canonical lowercase filesystem name for an open Windows pin."""
    reader = getattr(gg_winfs if winfs is None else winfs, "_pinned_filesystem_name", None)
    if reader is None:
        return "unknown"
    try:
        return _normalize_filesystem_name(reader(directory))
    except Exception:
        return "unknown"


def _path_filesystem_type(path) -> str:
    """Best-effort canonical filesystem name for lock status diagnostics."""
    try:
        if sys.platform == "win32":
            return _normalize_filesystem_name(gg_winfs._path_filesystem_name(path))
        fd = open_directory_nofollow(path)
        try:
            return _fd_filesystem_type(fd)
        finally:
            os.close(fd)
    except Exception:
        return "unknown"
