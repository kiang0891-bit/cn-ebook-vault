"""Filesystem boundaries for local library operations."""

import ctypes
import errno
import hashlib
import os
import shutil
import stat
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path


class FilePolicyError(ValueError):
    """A path cannot be used safely by the catalog."""


def volume_identity(root: Path) -> tuple[int, int]:
    try:
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise OSError("挂载点不是普通目录")
        if root.is_relative_to("/Volumes") and not os.path.ismount(root):
            raise OSError("无已挂载卷")
    except OSError as exc:
        raise FilePolicyError(f"移动硬盘未挂载或暂时不可用：{root}") from exc
    return info.st_dev, info.st_ino


def volume_is_mounted(root: Path) -> bool:
    try:
        volume_identity(root)
    except FilePolicyError:
        return False
    return True


def relative_parts(relative: str | Path) -> tuple[str, ...]:
    if not isinstance(relative, (str, Path)):
        raise FilePolicyError("路径格式无效")
    raw = str(relative)
    if not raw or raw.startswith("/") or "\\" in raw or "\x00" in raw:
        raise FilePolicyError("需要目录范围内的相对路径")
    parts = tuple(raw.split("/"))
    if any(x in ("", ".", "..") or x.startswith("._") for x in parts):
        raise FilePolicyError("路径含无效段或 AppleDouble 元数据")
    return parts


def exfat_component(name: str) -> str:
    if (not isinstance(name, str) or not name or name in (".", "..") or
            name.startswith(".") or name.endswith((" ", ".")) or
            any(ord(c) < 32 or c in '<>:"/\\|?*' for c in name)):
        raise FilePolicyError("文件名含 exFAT 不支持的字符、前导点或结尾空格")
    if len(name.encode("utf-16-le")) // 2 > 255:
        raise FilePolicyError("文件名超过 exFAT 的 255 字符限制")
    return name


def checked_path(root: Path, relative: str | Path, *, kind: str) -> Path:
    parts = relative_parts(relative)
    if root.is_symlink():
        raise FilePolicyError(f"根目录不能是软链接：{root}")
    current = root
    for i, name in enumerate(parts):
        current /= name
        mode = current.lstat().st_mode
        directory = i < len(parts) - 1 or kind == "directory"
        if not (stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode)):
            raise FilePolicyError(f"需要普通{'目录' if directory else '文件'}：{current}")
    return current


@contextmanager
def parent_fd(root: Path, relative: str | Path, *, create: bool = False):
    parts = relative_parts(relative)
    if sys.platform == "win32":
        raise FilePolicyError("Windows 预览版暂不支持物理入库、移库或隔离，请保留原件并在 macOS 上操作。")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    identity = volume_identity(root) if root.is_relative_to("/Volumes") else None
    fd = os.open(root, flags)
    try:
        if identity is not None:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) != identity:
                raise FilePolicyError(f"挂载设备在打开目录时已更换：{root}")
        for name in parts[:-1]:
            if create:
                try:
                    os.mkdir(name, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, parts[-1]
    finally:
        os.close(fd)


def _rename_exclusive(src_fd: int, src: str, dest_fd: int, dest: str) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename = libc.renameatx_np
        exclusive = 0x00000004  # RENAME_EXCL
    elif sys.platform.startswith("linux"):
        rename = getattr(libc, "renameat2", None)
        exclusive = 1  # RENAME_NOREPLACE
    else:
        rename = None
    if rename is None:
        raise OSError(errno.ENOTSUP, "此平台缺少防覆盖的原子重命名")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(src_fd, os.fsencode(src), dest_fd, os.fsencode(dest), exclusive) == 0:
        return
    error = ctypes.get_errno()
    if error in {errno.ENOTSUP, errno.EOPNOTSUPP}:
        _rename_over_reservation(src_fd, src, dest_fd, dest)
        return
    raise OSError(error, os.strerror(error), dest)


def _rename_over_reservation(src_fd: int, src: str, dest_fd: int, dest: str) -> None:
    # macOS exFAT lacks RENAME_EXCL. O_EXCL reserves the name across workers.
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dest_fd)
    try:
        reservation = file_stamp(os.fstat(fd))

        def still_reserved():
            try:
                info = os.stat(dest, dir_fd=dest_fd, follow_symlinks=False)
            except OSError:
                return False
            return stat.S_ISREG(info.st_mode) and file_stamp(info) == reservation

        try:
            if not still_reserved():
                raise FilePolicyError(f"目标预留文件已变化：{dest}")
            os.rename(src, dest, src_dir_fd=src_fd, dst_dir_fd=dest_fd)
        except BaseException:
            if still_reserved():
                os.unlink(dest, dir_fd=dest_fd)
            raise
    finally:
        os.close(fd)


def _entry_at(fd: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _companion_digest(fd: int, name: str) -> bytes | None:
    try:
        source = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return None
    with os.fdopen(source, "rb") as reader:
        info = os.fstat(reader.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise FilePolicyError(f"AppleDouble 元数据不是普通文件：{name}")
        digest = hashlib.sha256()
        for chunk in iter(lambda: reader.read(1024 * 1024), b""):
            digest.update(chunk)
        if file_stamp(os.fstat(reader.fileno())) != file_stamp(info):
            raise FilePolicyError(f"AppleDouble 元数据在校验期间已变化：{name}")
        return digest.digest()


def _rollback_without_moving_companion(src_fd: int, src: str, dest_fd: int, dest: str) -> None:
    # Darwin may remove the companion at the old name during a reverse primary
    # rename if it finds no companion with the new name. Move it aside first.
    companion = f"._{src}"
    temporary = f".library-companion-{uuid.uuid4().hex}"
    _rename_exclusive(src_fd, companion, src_fd, temporary)
    try:
        _rename_exclusive(dest_fd, dest, src_fd, src)
    finally:
        try:
            _rename_exclusive(src_fd, temporary, src_fd, companion)
        except (OSError, FilePolicyError) as exc:
            raise FilePolicyError(f"原 AppleDouble 元数据保留在 {temporary}，请恢复为 {companion}") from exc


def _move_with_companion(src_fd: int, src: str, dest_fd: int, dest: str) -> None:
    src_companion = f"._{src}"
    dst_companion = f"._{dest}"
    if _entry_at(dest_fd, dst_companion) is not None:
        raise FileExistsError(errno.EEXIST, "目标已有 AppleDouble 元数据", dst_companion)
    digest = _companion_digest(src_fd, src_companion)
    if digest is not None and len(dst_companion.encode("utf-16-le")) // 2 > 255:
        raise FilePolicyError(f"目标文件名过长，AppleDouble 元数据无法一起移动：{dest}")
    _rename_exclusive(src_fd, src, dest_fd, dest)
    if digest is None:
        return

    try:
        old_digest = _companion_digest(src_fd, src_companion)
        new_digest = _companion_digest(dest_fd, dst_companion)
        if old_digest is None and new_digest == digest:
            return  # macOS moved the companion with the primary file.
        if old_digest == digest and new_digest is None:
            _rename_exclusive(src_fd, src_companion, dest_fd, dst_companion)
            if (_entry_at(src_fd, src_companion) is None
                    and _companion_digest(dest_fd, dst_companion) == digest):
                return
        raise FilePolicyError("移动后无法校验 AppleDouble 元数据")
    except (OSError, FilePolicyError) as exc:
        try:
            # If another application filled either name, leave both assets in
            # place. A reverse rename could overwrite its AppleDouble file.
            if (_entry_at(dest_fd, dst_companion) is None
                    and _companion_digest(src_fd, src_companion) == digest
                    and _entry_at(src_fd, src) is None):
                _rollback_without_moving_companion(src_fd, src, dest_fd, dest)
            else:
                raise FilePolicyError("AppleDouble 状态已变化")
        except (OSError, FilePolicyError) as rollback_exc:
            raise FilePolicyError(
                f"未能同步移回 {dest} 至 {src}。请保留两处文件和 AppleDouble 元数据。{rollback_exc}"
            ) from exc
        raise


def move_file(src_root: Path, src: str | Path, dest_root: Path, dest: str | Path,
              *, create_parent: bool = False) -> None:
    with parent_fd(src_root, src) as (src_fd, src_name), parent_fd(
        dest_root, dest, create=create_parent
    ) as (dest_fd, dest_name):
        if not stat.S_ISREG(os.stat(src_name, dir_fd=src_fd, follow_symlinks=False).st_mode):
            raise FilePolicyError(f"源文件已变化或为软链接：{src}")
        _move_with_companion(src_fd, src_name, dest_fd, dest_name)


def file_stamp(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def stage_copy(src_root: Path, src: str | Path, dest_root: Path, dest: str | Path,
               *, create_parent: bool = False) -> tuple[str, tuple[int, int, int, int]]:
    """Write and flush a hidden same-directory staging file before publishing it."""
    stage_name = f".library-transfer-{uuid.uuid4().hex}.tmp"
    with parent_fd(src_root, src) as (src_fd, src_name), parent_fd(
        dest_root, dest, create=create_parent
    ) as (dest_fd, dest_name):
        try:
            os.stat(dest_name, dir_fd=dest_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError(errno.EEXIST, "目标已存在同名文件", dest_name)
        read_fd = os.open(src_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=src_fd)
        with os.fdopen(read_fd, "rb") as reader:
            info = os.fstat(reader.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise FilePolicyError(f"源路径不是普通文件：{src}")
            stamp = file_stamp(info)
            write_fd = os.open(stage_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=dest_fd)
            try:
                with os.fdopen(write_fd, "wb") as writer:
                    shutil.copyfileobj(reader, writer, length=1024 * 1024)
                    writer.flush()
                    if os.fstat(writer.fileno()).st_size != info.st_size or file_stamp(os.fstat(reader.fileno())) != stamp:
                        raise FilePolicyError(f"复制过程中源文件发生变化：{src}")
                    os.utime(writer.fileno(), ns=(info.st_atime_ns, info.st_mtime_ns))
                    os.fsync(writer.fileno())
            except BaseException:
                try:
                    os.unlink(stage_name, dir_fd=dest_fd)
                except OSError:
                    pass
                raise
    stage = str(Path(*relative_parts(dest)[:-1]) / stage_name)
    return stage, stamp


def remove_stage(root: Path, relative: str | Path) -> None:
    if not Path(relative).name.startswith(".library-transfer-"):
        raise FilePolicyError("仅可清理应用的临时传输文件")
    try:
        with parent_fd(root, relative) as (fd, name):
            os.unlink(name, dir_fd=fd)
    except FileNotFoundError:
        pass


def retire_intake_source(root: Path, relative: str | Path, stamp: tuple[int, int, int, int]) -> None:
    """Remove the unchanged intake original after its copy and catalog commit."""
    with parent_fd(root, relative) as (fd, name):
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or file_stamp(info) != stamp:
            raise FilePolicyError(f"源文件已变化，保留原件：{relative}")
        if _entry_at(fd, "._" + name) is not None:
            raise FilePolicyError(f"源文件含随附元数据，原件和元数据均保留：{relative}")
        os.unlink(name, dir_fd=fd)
