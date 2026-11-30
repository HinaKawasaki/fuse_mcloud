"""写回上传、目录创建、真删除的离线回归测试（不需要真实挂载）。"""
import errno
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest
import trio

SRC_DIR = Path(__file__).resolve().parent.parent  # 仓库根（mcloud_fuse/ 所在目录）
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from fakes import FakeCloud  # noqa: E402

from mcloud_fuse.cache.data_cache import DataCache  # noqa: E402
from mcloud_fuse.cache.meta_cache import MetaCache  # noqa: E402
from mcloud_fuse.fuse.fuse_ops import MCloudFuseOps  # noqa: E402
from mcloud_fuse.journal import BUILDING
from mcloud_fuse.mapping.id_map import PENDING_FILE_ID_PREFIX, InodeMapper  # noqa: E402
from mcloud_fuse.mapping.tree import DirectoryTree  # noqa: E402


@pytest.fixture()
def env():
    tmp = Path(tempfile.mkdtemp(prefix="mcloud-wb-"))
    cloud = FakeCloud()
    mapper = InodeMapper(root_file_id="root")
    tree = DirectoryTree(mapper=mapper)
    cache = DataCache(
        client_wrapper=cloud,
        cache_dir=tmp / "cache",
        write_back_dir=tmp / "wb",
        max_size_mb=64,
    )
    ops = MCloudFuseOps(mapper, tree, MetaCache(ttl=2.0), cache, cloud)
    try:
        yield ops, cloud, mapper, tree
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_create_write_release_uploads(env):
    ops, cloud, mapper, _ = env
    fi, attrs = trio.run(ops.create, 1, b"new.txt", 0o644, os.O_WRONLY | os.O_CREAT, None)
    assert mapper.get_by_inode(attrs.st_ino).file_id.startswith(PENDING_FILE_ID_PREFIX)

    written = trio.run(ops.write, fi.fh, 0, b"brand new")
    assert written == 9
    trio.run(ops.release, fi.fh)

    entry = mapper.get_by_inode(attrs.st_ino)
    assert not entry.file_id.startswith(PENDING_FILE_ID_PREFIX)
    assert entry.size == 9
    assert ("new.txt", b"brand new") in cloud.uploads

    # 读回：release 时已把上传内容登记为本地读缓存
    fi2 = trio.run(ops.open, attrs.st_ino, os.O_RDONLY, None)
    assert trio.run(ops.read, fi2.fh, 0, 100) == b"brand new"
    trio.run(ops.release, fi2.fh)


def test_overwrite_existing_file(env):
    ops, cloud, mapper, _ = env
    entry = mapper.get_by_path("/a.txt") or mapper.allocate_or_update(
        "f_a", "/a.txt", False, parent_inode=1, size=3
    )

    fi = trio.run(ops.open, entry.inode, os.O_WRONLY, None)
    trio.run(ops.write, fi.fh, 0, b"replaced")
    trio.run(ops.release, fi.fh)

    fresh = mapper.get_by_inode(entry.inode)
    assert fresh.file_id != "f_a"
    assert fresh.size == 8
    assert ("a.txt", b"replaced") in cloud.uploads


def test_mkdir_creates_cloud_folder(env):
    ops, cloud, mapper, _ = env
    attrs = trio.run(ops.mkdir, 1, b"docs", 0o755, None)
    entry = mapper.get_by_inode(attrs.st_ino)
    assert entry.is_dir
    assert any(i["name"] == "docs" and i.get("isDir") for i in cloud.dirs["root"])
    assert mapper.get_by_path("/docs") is entry


def test_unlink_deletes_cloud_object(env):
    """rm 语义：直接调用后端 delete，不再登记墓碑或复制副本。"""
    ops, cloud, mapper, _ = env
    mapper.get_by_path("/a.txt") or mapper.allocate_or_update(
        "f_a", "/a.txt", False, parent_inode=1, size=3
    )
    trio.run(ops.unlink, 1, b"a.txt", None)

    assert mapper.get_by_path("/a.txt") is None
    assert cloud.deleted == [("f_a", True)], "默认应调用永久删除（permanent=True）"
    assert cloud.copies == []


def test_deleted_file_does_not_resurrect(env):
    """后端真删后，重新列举不应再出现该对象。"""
    ops, cloud, mapper, tree = env
    trio.run(ops._load_directory, 1)
    assert mapper.get_by_path("/a.txt") is not None

    trio.run(ops.unlink, 1, b"a.txt", None)
    assert mapper.get_by_path("/a.txt") is None

    tree.mark_directory_stale(1)
    ops.meta_cache.invalidate_readdir(1)
    trio.run(ops._load_directory, 1)
    assert mapper.get_by_path("/a.txt") is None


def test_rename_directory_uses_backend_primitive(env):
    """目录改名不再 ENOSYS：同目录走 rename，跨目录走 move。"""
    ops, cloud, mapper, _ = env
    attrs = trio.run(ops.mkdir, 1, b"docs", 0o755, None)
    entry = mapper.get_by_inode(attrs.st_ino)

    trio.run(ops.rename, 1, b"docs", 1, b"docs2", 0)
    assert mapper.get_by_path("/docs2") is not None
    assert any(name == "docs2" for _, name in cloud.renames)

    moved = mapper.get_by_path("/docs2")
    assert moved.file_id == entry.file_id


def test_cloud_index_lag_does_not_drop_new_file(env):
    """云盘搜索索引最终一致：刚上传的文件短期内列举不到，也不能被对账清理掉。"""
    ops, cloud, mapper, tree = env
    fi, attrs = trio.run(ops.create, 1, b"lag.txt", 0o644, os.O_WRONLY | os.O_CREAT, None)
    trio.run(ops.write, fi.fh, 0, b"data")
    trio.run(ops.release, fi.fh)
    assert mapper.get_by_path("/lag.txt") is not None

    # 模拟索引尚未收录：把新文件从云端列举结果里拿掉
    uploaded = next(i for i in cloud.dirs["root"] if i["name"] == "lag.txt")
    cloud.dirs["root"] = [i for i in cloud.dirs["root"] if i["name"] != "lag.txt"]
    tree.mark_directory_stale(1)
    ops.meta_cache.invalidate_readdir(1)
    trio.run(ops._load_directory, 1)
    assert mapper.get_by_path("/lag.txt") is not None, "索引宽限期内不应被清理"

    # 索引追上后恢复正常：再次列举采用云端结果并撤销宽限期
    cloud.dirs["root"].append(uploaded)
    tree.mark_directory_stale(1)
    ops.meta_cache.invalidate_readdir(1)
    trio.run(ops._load_directory, 1)
    entry = mapper.get_by_path("/lag.txt")
    assert entry is not None
    assert entry.file_id == uploaded["id"]
    assert not tree.is_recent(entry.inode)


def test_truncate_via_setattr(env):
    from types import SimpleNamespace

    import pyfuse3

    ops, cloud, mapper, _ = env
    entry = mapper.get_by_path("/a.txt") or mapper.allocate_or_update(
        "f_a", "/a.txt", False, parent_inode=1, size=3
    )
    # pyfuse3.SetattrFields 的属性只读，测试里用等价的轻量对象替代
    fields = SimpleNamespace(update_size=True, update_mode=False)
    attr = pyfuse3.EntryAttributes()
    attr.st_size = 1

    result = trio.run(ops.setattr, entry.inode, attr, fields, None, None)
    assert result.st_size == 1
    fresh = mapper.get_by_inode(entry.inode)
    assert fresh.size == 1
    assert any(name == "a.txt" and payload == b"o" for name, payload in cloud.uploads)


def test_fsync_keeps_buffer_then_release_finalizes(env):
    """fsync 中途提交不能破坏后续写入；release 才把暂存收尾进读缓存。"""
    ops, cloud, mapper, _ = env
    fi, attrs = trio.run(ops.create, 1, b"fsync.txt", 0o644, os.O_WRONLY | os.O_CREAT, None)

    trio.run(ops.write, fi.fh, 0, b"part1")
    trio.run(ops.fsync, fi.fh, False)

    buffer_path = ops._write_state[fi.fh]["buffer"]
    assert buffer_path.exists(), "fsync 后暂存被删会导致后续写入丢失"

    trio.run(ops.write, fi.fh, 5, b"part2")
    trio.run(ops.release, fi.fh)

    # release 收尾：暂存改名进缓存，不再存在
    assert not buffer_path.exists()
    entry = mapper.get_by_inode(attrs.st_ino)
    assert entry.size == 10
    cache_path = ops.data_cache.get_cache_path(entry.file_id)
    assert cache_path is not None and cache_path.exists()
    assert cache_path.read_bytes() == b"part1part2"

    fi2 = trio.run(ops.open, attrs.st_ino, os.O_RDONLY, None)
    assert trio.run(ops.read, fi2.fh, 0, 100) == b"part1part2"
    trio.run(ops.release, fi2.fh)


def test_two_write_handles_are_isolated(env):
    """同一 inode 被打开两次写：两个句柄各自一份暂存，谁也不覆盖谁。"""
    ops, cloud, mapper, _ = env
    entry = mapper.get_by_path("/a.txt") or mapper.allocate_or_update(
        "f_a", "/a.txt", False, parent_inode=1, size=3
    )

    first = trio.run(ops.open, entry.inode, os.O_WRONLY, None)
    second = trio.run(ops.open, entry.inode, os.O_WRONLY, None)
    assert first.fh != second.fh, "写句柄不能复用 inode 当 fh"

    trio.run(ops.write, first.fh, 0, b"from-first")
    trio.run(ops.write, second.fh, 0, b"from-second!")

    first_state = ops._write_state[first.fh]
    second_state = ops._write_state[second.fh]
    assert first_state["buffer"] != second_state["buffer"]
    assert first_state["key"] != second_state["key"]
    assert first_state["buffer"].read_bytes() == b"from-first"
    assert second_state["buffer"].read_bytes() == b"from-second!"

    # 先关第一个：第二个句柄的暂存不能被删除/截断
    trio.run(ops.release, first.fh)
    assert second_state["buffer"].exists()
    trio.run(ops.release, second.fh)

    uploaded = [payload for name, payload in cloud.uploads if name == "a.txt"]
    assert b"from-first" in uploaded
    assert b"from-second!" in uploaded


def test_flush_uploads_and_release_does_not_reupload(env):
    """flush（close 前的钩子）要把数据传上去，release 不再重复上传。"""
    ops, cloud, mapper, _ = env
    fi, attrs = trio.run(ops.create, 1, b"flush.txt", 0o644, os.O_WRONLY | os.O_CREAT, None)

    trio.run(ops.write, fi.fh, 0, b"via flush")
    trio.run(ops.flush, fi.fh)

    assert ("flush.txt", b"via flush") in cloud.uploads
    before = len(cloud.uploads)

    trio.run(ops.release, fi.fh)
    assert len(cloud.uploads) == before, "flush 已上传过，release 不应再传一次"
    assert mapper.get_by_inode(attrs.st_ino).size == 9


def test_deleting_pending_file_discards_its_buffer(env):
    """新建文件还没上传就被 unlink：暂存与 journal 都要清掉，不留孤儿。"""
    ops, cloud, mapper, _ = env
    fi, attrs = trio.run(ops.create, 1, b"tmp.txt", 0o644, os.O_WRONLY | os.O_CREAT, None)
    trio.run(ops.write, fi.fh, 0, b"never uploaded")
    buffer_path = ops._write_state[fi.fh]["buffer"]

    trio.run(ops.unlink, 1, b"tmp.txt", None)

    assert not buffer_path.exists()
    assert ops._write_state == {}
    assert ops.data_cache.pending_uploads() == {}
    assert not cloud.uploads


def test_flush_keeps_tracking_for_later_writes(env):
    """flush 上传后如果还有写入，崩溃时不能被当成「已全部上传」。"""
    ops, cloud, mapper, _ = env
    fi, attrs = trio.run(ops.create, 1, b"later.txt", 0o644, os.O_WRONLY | os.O_CREAT, None)
    trio.run(ops.write, fi.fh, 0, b"part1")
    trio.run(ops.flush, fi.fh)

    key = ops._write_state[fi.fh]["key"]
    assert ops.data_cache._journal.entries(BUILDING), "flush 后必须重新登记写回日志"

    trio.run(ops.write, fi.fh, 5, b"part2")
    cache = ops.data_cache
    journal_path = cache.journal_path
    cache.close()

    # 模拟崩溃：不 release，重新打开同一份日志
    second = DataCache(
        client_wrapper=cloud,
        cache_dir=cache.cache_dir,
        write_back_dir=cache.write_back_dir,
        journal_db=journal_path,
    )
    try:
        assert second.recover_pending_uploads() == 0
        assert ("later.txt", b"part1part2") not in cloud.uploads
        assert key in second.lost_uploads(), "半成品应标记 lost，而不是补传"
    finally:
        second.close()


def test_write_back_enospc_surfaces_as_enospc(env, monkeypatch):
    """写回上限/磁盘满必须让应用看到 ENOSPC，而不是笼统的 EIO。"""
    ops, cloud, mapper, _ = env
    fi, attrs = trio.run(ops.create, 1, b"big.txt", 0o644, os.O_WRONLY | os.O_CREAT, None)

    def _boom(_growth):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(ops.data_cache, "ensure_write_back_capacity", _boom)
    import pyfuse3

    with pytest.raises(pyfuse3.FUSEError) as excinfo:
        trio.run(ops.write, fi.fh, 0, b"x" * 128)
    assert excinfo.value.errno == errno.ENOSPC


def test_api_status_maps_to_real_errno():
    """失败不再是统一的 EIO：HTTP 状态要翻译成有意义的 errno。"""
    from mcloud_fuse.errors import MCloudAPIException, MCloudAuthException

    cases = {
        404: errno.ENOENT,
        409: errno.EEXIST,
        401: errno.EACCES,
        429: errno.EAGAIN,
        507: errno.ENOSPC,
        500: errno.EIO,
        503: errno.EBUSY,
    }
    for status, expected in cases.items():
        error = MCloudFuseOps._to_fuse_error(MCloudAPIException("x", status=status))
        assert error.errno == expected, status

    assert MCloudFuseOps._to_fuse_error(MCloudAuthException("expired")).errno == errno.EACCES
    # 没有任何结构化信息时仍退回 EIO，不会假装成功
    assert MCloudFuseOps._to_fuse_error(MCloudAPIException("未知")).errno == errno.EIO


def test_write_times_out_as_eio_instead_of_hanging(env, monkeypatch):
    """上传卡死时 close/flush 必须按 EIO 返回，而且写回日志要留下 pending。

    断线后 TCP 可能半开：既没有 RST 也没有数据，requests 的分片超时之前
    调用方会一直挂着。硬超时把工作线程放弃掉（不占 trio 配额），应用立刻
    看到失败；日志停在 pending，下次挂载仍可补传，不是静默丢弃。
    """
    import threading
    import time

    import pyfuse3

    ops, cloud, mapper, _ = env
    gate = threading.Event()

    def _hang(*_args, **_kwargs):
        gate.wait(10)
        return None

    monkeypatch.setattr(cloud, "upload_file", _hang)
    ops._io_write_timeout = 0.2

    fi, _attrs = trio.run(
        ops.create, 1, b"slow.txt", 0o644, os.O_WRONLY | os.O_CREAT, None
    )
    trio.run(ops.write, fi.fh, 0, b"data")

    started = time.monotonic()
    with pytest.raises(pyfuse3.FUSEError) as excinfo:
        trio.run(ops.flush, fi.fh)
    elapsed = time.monotonic() - started

    assert excinfo.value.errno == errno.EIO
    assert elapsed < 5, f"超时没有生效：flush 花了 {elapsed:.1f}s"
    assert ops.data_cache.pending_uploads(), "超时的写回应留在 pending，而不是被丢弃"
    gate.set()
