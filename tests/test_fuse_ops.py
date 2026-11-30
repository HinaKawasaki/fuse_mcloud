"""MCloudFuseOps 基础回调 smoke test（getattr / lookup / readdir / 读句柄）。"""
import os
import sys
import threading
from pathlib import Path

import trio

SRC_DIR = Path(__file__).resolve().parent.parent  # 仓库根（mcloud_fuse/ 所在目录）
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mcloud_fuse.cache.data_cache import DataCache  # noqa: E402
from mcloud_fuse.cache.meta_cache import MetaCache  # noqa: E402
from mcloud_fuse.client.wrapper import CloudItem  # noqa: E402
from mcloud_fuse.fuse.fuse_ops import MCloudFuseOps  # noqa: E402
from mcloud_fuse.mapping.id_map import InodeMapper  # noqa: E402
from mcloud_fuse.mapping.tree import DirectoryTree  # noqa: E402


class DummyWrapper:
    """只提供目录列举与配额能力的替身。"""

    def quota(self):
        from mcloud_fuse.client.web139 import DiskQuota

        return DiskQuota(total_mb=1000, free_mb=400, used_mb=600, raw={})

    def list_directory(self, dir_file_id, **kwargs):
        if dir_file_id == "root_123":
            return [CloudItem("fid_doc", "doc", True, 0, "", dir_file_id)]
        if dir_file_id == "fid_doc":
            return [CloudItem("fid_test", "test.txt", False, 128, "", dir_file_id)]
        return []

    def iter_directory(self, dir_file_id, **kwargs):
        yield self.list_directory(dir_file_id)


class DownloadingWrapper(DummyWrapper):
    """在 DummyWrapper 之上补一个 download_file，供真实 DataCache 的读路径使用。"""

    def __init__(self, contents):
        self.contents = contents

    def download_file(self, file_id, local_save_path):
        local_save_path.parent.mkdir(parents=True, exist_ok=True)
        local_save_path.write_bytes(self.contents[file_id])
        return local_save_path


class DummyDataCache:
    def prepare_file_for_read(self, file_id, file_name):
        return Path("/tmp/fuse_ops_test") / file_name


class RangeDownloadingWrapper(DownloadingWrapper):
    """在假云盘上再补一个支持 Range 的 download_range。"""

    def __init__(self, contents, supports_range=True):
        super().__init__(contents)
        self.supports_range = supports_range
        self.range_calls = []
        self.full_calls = []

    def download_file(self, file_id, local_save_path):
        self.full_calls.append(file_id)
        return super().download_file(file_id, local_save_path)

    def download_range(self, file_id, local_save_path, offset, length, expected_total=None):
        self.range_calls.append((offset, length))
        path = Path(local_save_path)
        payload = self.contents[file_id]
        if not self.supports_range:
            path.write_bytes(payload)
            return None
        chunk = payload[offset : offset + length]
        with open(path, "r+b") as handle:
            handle.seek(offset)
            handle.write(chunk)
        return len(chunk)


def build_ops(data_cache=None, wrapper=None):
    mapper = InodeMapper(root_file_id="root_123")
    tree = DirectoryTree(mapper=mapper)
    return MCloudFuseOps(
        mapper=mapper,
        tree=tree,
        meta_cache=MetaCache(),
        data_cache=data_cache if data_cache is not None else DummyDataCache(),
        wrapper=wrapper if wrapper is not None else DummyWrapper(),
    )


def test_getattr_root():
    ops = build_ops()
    root_attr = trio.run(ops.getattr, 1)
    assert root_attr.st_ino == 1
    assert root_attr.st_mode & 0o40000  # S_IFDIR


def test_lookup_and_getattr_child():
    ops = build_ops()
    doc_attr = trio.run(ops.lookup, 1, b"doc")
    file_attr = trio.run(ops.lookup, doc_attr.st_ino, b"test.txt")
    assert file_attr.st_size == 128
    assert file_attr.st_mode & 0o100000  # S_IFREG


def test_missing_lookup_raises():
    ops = build_ops()
    trio.run(ops.lookup, 1, b"doc")
    doc_inode = ops.mapper.get_by_path("/doc").inode
    try:
        trio.run(ops.lookup, doc_inode, b"missing")
    except Exception:
        pass
    else:  # pragma: no cover
        raise AssertionError("missing entry should raise")


def _make_read_ops(tmp_path, payload=b"x" * 128):
    wrapper = DownloadingWrapper({"fid_test": payload})
    cache = DataCache(
        client_wrapper=wrapper,
        cache_dir=tmp_path / "cache",
        write_back_dir=tmp_path / "wb",
        max_size_mb=1,
        lazy_read=False,
    )
    ops = build_ops(data_cache=cache, wrapper=wrapper)
    doc_attr = trio.run(ops.lookup, 1, b"doc")
    file_attr = trio.run(ops.lookup, doc_attr.st_ino, b"test.txt")
    return ops, cache, file_attr.st_ino


def test_read_survives_cache_invalidation(tmp_path):
    """回归：读句柄打开期间缓存条目被淘汰/作废，read() 仍须返回正确内容。

    修复前 ``read()`` 每次都按路径重新 ``open``，LRU 淘汰把该路径 unlink 掉之后
    正在读的文件会突然报 EBADF（下载另一个文件就可能触发）。
    """
    payload = b"x" * 128
    ops, cache, inode = _make_read_ops(tmp_path, payload)

    finfo = trio.run(ops.open, inode, os.O_RDONLY)
    cache_path = cache.get_cache_path("fid_test")
    assert cache_path is not None
    assert cache.pinned_count("fid_test") == 1

    # 模拟并发淘汰 / 覆盖写把缓存条目作废：句柄还开着
    cache.invalidate_file_cache("fid_test")
    assert cache_path.exists(), "仍有句柄占用时只能延迟删除"

    assert trio.run(ops.read, finfo.fh, 0, len(payload)) == payload
    assert trio.run(ops.read, finfo.fh, 4, 8) == payload[4:12]

    trio.run(ops.release, finfo.fh)
    assert cache.pinned_count("fid_test") == 0
    assert not cache_path.exists(), "最后一个句柄关闭后应真正删除"


def test_concurrent_read_opens_get_independent_handles(tmp_path):
    """同一 inode 打开两次必须拿到不同 fh，否则 release 会错关别人的 fd。"""
    payload = b"x" * 128
    ops, cache, inode = _make_read_ops(tmp_path, payload)

    first = trio.run(ops.open, inode, os.O_RDONLY)
    second = trio.run(ops.open, inode, os.O_RDONLY)

    assert first.fh != second.fh
    assert cache.pinned_count("fid_test") == 2

    trio.run(ops.release, first.fh)
    assert cache.pinned_count("fid_test") == 1
    # 第一个句柄关闭后，第二个仍必须可读
    assert trio.run(ops.read, second.fh, 0, len(payload)) == payload

    trio.run(ops.release, second.fh)
    assert cache.pinned_count("fid_test") == 0


def _make_lazy_read_ops(tmp_path, payload, supports_range=True):
    wrapper = RangeDownloadingWrapper({"fid_test": payload}, supports_range=supports_range)
    cache = DataCache(
        client_wrapper=wrapper,
        cache_dir=tmp_path / "cache",
        write_back_dir=tmp_path / "wb",
        max_size_mb=64,
        eager_download_limit_bytes=64,  # 让 128 字节的测试文件走按需读
        range_chunk_bytes=64,
    )
    ops = build_ops(data_cache=cache, wrapper=wrapper)
    doc_attr = trio.run(ops.lookup, 1, b"doc")
    file_attr = trio.run(ops.lookup, doc_attr.st_ino, b"test.txt")
    return ops, cache, wrapper, file_attr.st_ino


def test_large_file_is_read_on_demand(tmp_path):
    """超过阈值的文件 open 时不应整文件下载，read 只按需取分片。"""
    payload = bytes(range(128))
    ops, cache, wrapper, inode = _make_lazy_read_ops(tmp_path, payload)

    finfo = trio.run(ops.open, inode, os.O_RDONLY)
    assert wrapper.full_calls == [], "open 不应触发整文件下载"
    assert cache.is_partial("fid_test") is True

    assert trio.run(ops.read, finfo.fh, 0, 16) == payload[:16]
    assert wrapper.range_calls == [(0, 64)]

    assert trio.run(ops.read, finfo.fh, 64, 16) == payload[64:80]
    assert wrapper.range_calls == [(0, 64), (64, 64)]

    # 已覆盖的分片不再重复请求
    assert trio.run(ops.read, finfo.fh, 0, 16) == payload[:16]
    assert len(wrapper.range_calls) == 2

    trio.run(ops.release, finfo.fh)
    assert cache.pinned_count("fid_test") == 0


def test_lazy_read_falls_back_when_server_ignores_range(tmp_path):
    """服务端忽略 Range 时，一次读就把整文件落盘并转为完整缓存。"""
    payload = bytes(range(128))
    ops, cache, wrapper, inode = _make_lazy_read_ops(
        tmp_path, payload, supports_range=False
    )

    finfo = trio.run(ops.open, inode, os.O_RDONLY)
    assert trio.run(ops.read, finfo.fh, 0, 16) == payload[:16]

    assert cache.is_partial("fid_test") is False
    assert wrapper.full_calls == []  # 走的是 download_range 的 200 分支
    assert wrapper.range_calls == [(0, 64)]
    # 后续读取直接命中本地完整缓存
    assert trio.run(ops.read, finfo.fh, 64, 16) == payload[64:80]
    assert len(wrapper.range_calls) == 1

    trio.run(ops.release, finfo.fh)


def test_statfs_uses_real_quota():
    stats = trio.run(build_ops().statfs)
    block = 4096
    assert stats.f_blocks == 1000 * 1024 * 1024 // block
    assert stats.f_bfree == 400 * 1024 * 1024 // block
    assert stats.f_bavail == stats.f_bfree
    assert stats.f_files == 0 and stats.f_ffree == 0, "inode 数未知时应报 0"


class NoQuotaWrapper(DummyWrapper):
    def quota(self):
        raise RuntimeError("quota unavailable")


def test_statfs_falls_back_when_quota_fails():
    stats = trio.run(build_ops(wrapper=NoQuotaWrapper()).statfs)
    assert stats.f_blocks == 1 << 34
    assert stats.f_bfree == 1 << 33


def test_conflict_maps_to_estale():
    import errno

    from mcloud_fuse.errors import MCloudConflictError

    err = build_ops()._to_fuse_error(MCloudConflictError("conflict"))
    assert err.errno == errno.ESTALE


class HangingRangeWrapper(RangeDownloadingWrapper):
    """download_range 永远不返回：模拟网络闪断后的半开 TCP（没有 RST、没有数据）。"""

    def __init__(self, contents):
        super().__init__(contents)
        self.release = threading.Event()

    def download_range(self, *args, **kwargs):
        # 有界等待：探针被放弃后线程仍在后台，别让它拖住 pytest 退出。
        self.release.wait(10)
        return 0


def test_read_times_out_as_eio_instead_of_hanging(tmp_path):
    """网络卡死时 read() 必须按 EIO 返回，而不是让内核无限等待。

    FUSE 这一侧没有超时：底层 socket 半开时 trio 会一直等工作线程，
    ``cat`` 就永远卡在 D 状态、什么都不报。有了硬超时后工作线程被放弃
    （不再占用 trio 配额），应用立刻看到 Input/output error。
    """
    import errno
    import time

    import pyfuse3
    import pytest

    wrapper = HangingRangeWrapper({"fid_test": b"x" * 128})
    cache = DataCache(
        client_wrapper=wrapper,
        cache_dir=tmp_path / "cache",
        write_back_dir=tmp_path / "wb",
        max_size_mb=64,
        eager_download_limit_bytes=1,  # 128 字节也走按需读
    )
    ops = build_ops(data_cache=cache, wrapper=wrapper)
    ops._io_read_timeout = 0.2

    doc_attr = trio.run(ops.lookup, 1, b"doc")
    file_attr = trio.run(ops.lookup, doc_attr.st_ino, b"test.txt")
    finfo = trio.run(ops.open, file_attr.st_ino, os.O_RDONLY)

    started = time.monotonic()
    with pytest.raises(pyfuse3.FUSEError) as excinfo:
        trio.run(ops.read, finfo.fh, 0, 16)
    elapsed = time.monotonic() - started

    assert excinfo.value.errno == errno.EIO
    assert elapsed < 5, f"超时没有生效：read 花了 {elapsed:.1f}s"
    wrapper.release.set()
