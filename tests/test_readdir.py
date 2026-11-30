"""目录列举回归测试。

针对 debug/log_repeat_location.log 暴露的问题：
- ls 出现大量重复行（同名条目被重复吐出）
- 列表内容来自全盘搜索而非当前目录，导致任意目录都能看到无关文件
- 分页 next_id 不稳定导致重复/遗漏
"""
import errno
import sys
from pathlib import Path

import pyfuse3
import pytest
import trio

SRC_DIR = Path(__file__).resolve().parent.parent  # 仓库根（mcloud_fuse/ 所在目录）
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mcloud_fuse.cache.meta_cache import MetaCache  # noqa: E402
from mcloud_fuse.client.wrapper import CloudItem  # noqa: E402
from mcloud_fuse.fuse.fuse_ops import MCloudFuseOps  # noqa: E402
from mcloud_fuse.mapping.id_map import InodeMapper  # noqa: E402
from mcloud_fuse.mapping.tree import DirectoryTree  # noqa: E402

# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------

class FakeWrapper:
    """按目录返回子项的假 wrapper；``iter_directory`` 模拟云端游标分页。"""

    def __init__(self, directories):
        self.directories = directories
        self.list_calls = []
        # 每次真正发出的分页请求：(dir_file_id, 第几页)。用来断言「先回首屏、
        # 后面的页等应用继续读再拉」。
        self.page_calls = []

    def _items(self, dir_file_id):
        return [
            CloudItem(
                file_id=item["id"],
                name=item["name"],
                is_dir=bool(item.get("isDir")),
                size=int(item.get("size") or 0),
                updated_at=str(item.get("updateTime") or ""),
                parent_id=dir_file_id,
            )
            for item in self.directories.get(dir_file_id, [])
        ]

    def list_directory(self, dir_file_id, recursive=False, page_limit=200, max_items=50000):
        """老接口：一次返回整目录（供 fallback 与其它测试使用）。"""
        self.list_calls.append(dir_file_id)
        return self._items(dir_file_id)

    def iter_directory(self, dir_file_id, page_limit=500, first_page_limit=None, max_items=50000):
        """按请求的页大小切页；第一页可以用更小的 first_page_limit。"""
        self.list_calls.append(dir_file_id)
        items = self._items(dir_file_id)[:max_items]
        size = max(1, int(first_page_limit or page_limit))
        step = max(1, int(page_limit))
        index = 0
        page_no = 0
        if not items:
            # 真实服务端对空目录也会回一页空结果
            self.page_calls.append((dir_file_id, page_no))
            yield []
            return
        while index < len(items):
            self.page_calls.append((dir_file_id, page_no))
            yield items[index : index + size]
            index += size
            size = step
            page_no += 1


class LegacyWrapper(FakeWrapper):
    """只有 list_directory 的老 wrapper：readdir 应退化为单页，行为不变。"""

    iter_directory = None


class StubDataCache:
    def prepare_file_for_read(self, file_id, file_name):
        return Path("/tmp/stub-cache") / f"{file_id}_{file_name}"


def make_ops(wrapper):
    mapper = InodeMapper(root_file_id="sandbox_root")
    tree = DirectoryTree(mapper=mapper)
    return MCloudFuseOps(
        mapper=mapper,
        tree=tree,
        meta_cache=MetaCache(),
        data_cache=StubDataCache(),
        wrapper=wrapper,
    )


class ReaddirCollector:
    """把 pyfuse3.readdir_reply 的调用收集起来，模拟内核侧读取。"""

    def __init__(self, stop_after=None):
        self.rows = []
        self.stop_after = stop_after

    def __call__(self, token, name, attrs, next_id):
        self.rows.append((name.decode("utf-8"), next_id, attrs.st_ino))
        return not (
            self.stop_after is not None and len(self.rows) >= self.stop_after
        )


# ---------------------------------------------------------------------------
# 直接测试 DirectoryTree 的去重与对账
# ---------------------------------------------------------------------------

def test_populate_deduplicates_same_name():
    mapper = InodeMapper(root_file_id="sandbox_root")
    tree = DirectoryTree(mapper=mapper)
    items = [
        {"id": "id_10", "name": "16", "isDir": True},
        {"id": "id_11", "name": "16", "isDir": True},
        {"id": "id_20", "name": "zotero", "isDir": True},
        {"id": "id_21", "name": "zotero", "isDir": True},
        {"id": "id_30", "name": "mozilla", "isDir": True},
        {"id": "id_40", "name": "readme.md", "isDir": False, "size": 10},
    ]
    entries = tree.populate_directory(1, items)
    names = [e.path.rsplit("/", 1)[-1] for e in entries]
    assert names == sorted(set(names), key=names.index)  # 无重复
    assert len(names) == len(set(names)) == 4
    assert len(tree.get_children(1)) == 4
    # 同一路径只允许一个 inode 占用
    assert len(mapper._path_to_inode) == 5  # 根 + 4 个子项


def test_populate_removes_stale_children():
    mapper = InodeMapper(root_file_id="sandbox_root")
    tree = DirectoryTree(mapper=mapper)
    tree.populate_directory(1, [
        {"id": "a", "name": "keep.txt"},
        {"id": "b", "name": "ghost.txt"},
    ])
    assert mapper.get_by_path("/ghost.txt") is not None

    # 云端删除 ghost.txt 后重新列举，本地必须同步消失
    tree.populate_directory(1, [{"id": "a", "name": "keep.txt"}])
    assert mapper.get_by_path("/keep.txt") is not None
    assert mapper.get_by_path("/ghost.txt") is None


def test_children_sorted_by_inode_and_reparenting():
    mapper = InodeMapper(root_file_id="root")
    tree = DirectoryTree(mapper=mapper)
    tree.populate_directory(1, [{"id": "d", "name": "docs", "isDir": True}])
    docs = mapper.get_by_path("/docs")

    tree.populate_directory(docs.inode, [
        {"id": "f2", "name": "b.txt"},
        {"id": "f1", "name": "a.txt"},
    ])
    inodes = mapper.get_children_inodes(docs.inode)
    assert inodes == sorted(inodes)
    assert len(inodes) == 2


# ---------------------------------------------------------------------------
# readdir / lookup 行为
# ---------------------------------------------------------------------------

def test_readdir_uses_directory_id_not_global_search(monkeypatch):
    """根目录只应列出沙箱根的子项，子目录只列自己的子项。"""
    wrapper = FakeWrapper({
        "sandbox_root": [
            {"id": "dir_docs", "name": "docs", "isDir": True},
            {"id": "file_a", "name": "a.txt", "size": 1},
        ],
        "dir_docs": [
            {"id": "file_b", "name": "b.txt", "size": 2},
            {"id": "file_c", "name": "c.txt", "size": 3},
        ],
    })
    ops = make_ops(wrapper)

    collected = ReaddirCollector()
    monkeypatch.setattr("pyfuse3.readdir_reply", collected)

    trio.run(ops.readdir, 1, 0, object())
    root_names = [name for name, _, _ in collected.rows]
    assert root_names == ["docs", "a.txt"]
    assert wrapper.list_calls == ["sandbox_root"]

    # 进入 /docs 再列举，只能看到 docs 的子项
    docs_inode = ops.mapper.get_by_path("/docs").inode
    collected2 = ReaddirCollector()
    monkeypatch.setattr("pyfuse3.readdir_reply", collected2)
    trio.run(ops.readdir, docs_inode, 0, object())

    assert [name for name, _, _ in collected2.rows] == ["b.txt", "c.txt"]
    assert wrapper.list_calls == ["sandbox_root", "dir_docs"]


def test_readdir_pagination_reports_each_entry_once(monkeypatch):
    wrapper = FakeWrapper({
        "sandbox_root": [
            {"id": f"file_{i}", "name": f"f{i}.txt"} for i in range(5)
        ],
    })
    ops = make_ops(wrapper)

    # 第一次：内核缓冲区在第 3 条后满
    first = ReaddirCollector(stop_after=3)
    monkeypatch.setattr("pyfuse3.readdir_reply", first)
    trio.run(ops.readdir, 1, 0, object())
    assert len(first.rows) == 3

    # 内核带着最后一条的 next_id 再次调用
    last_id = first.rows[-1][1]
    second = ReaddirCollector()
    monkeypatch.setattr("pyfuse3.readdir_reply", second)
    trio.run(ops.readdir, 1, last_id, object())

    emitted = [n for n, _, _ in first.rows] + [n for n, _, _ in second.rows]
    assert emitted == [f"f{i}.txt" for i in range(5)]
    assert len(emitted) == len(set(emitted)) == 5


def test_readdir_never_emits_duplicate_names(monkeypatch):
    wrapper = FakeWrapper({
        "sandbox_root": [
            {"id": "id_1", "name": "zotero", "isDir": True},
            {"id": "id_2", "name": "zotero", "isDir": True},
            {"id": "id_3", "name": "zotero", "isDir": True},
        ],
    })
    ops = make_ops(wrapper)
    collected = ReaddirCollector()
    monkeypatch.setattr("pyfuse3.readdir_reply", collected)
    trio.run(ops.readdir, 1, 0, object())
    names = [n for n, _, _ in collected.rows]
    assert names == ["zotero"]


def test_lookup_populates_correct_parent(monkeypatch):
    wrapper = FakeWrapper({
        "sandbox_root": [{"id": "dir_docs", "name": "docs", "isDir": True}],
        "dir_docs": [{"id": "file_a", "name": "a.txt", "size": 7}],
    })
    ops = make_ops(wrapper)

    root_attr = trio.run(ops.lookup, 1, b"docs")
    docs_inode = root_attr.st_ino

    child_attr = trio.run(ops.lookup, docs_inode, b"a.txt")
    assert child_attr.st_size == 7
    assert wrapper.list_calls == ["sandbox_root", "dir_docs"]

    with pytest.raises(pyfuse3.FUSEError) as excinfo:
        trio.run(ops.lookup, docs_inode, b"nope.txt")
    assert excinfo.value.errno == errno.ENOENT


# ---------------------------------------------------------------------------
# 增量（分片）列举
# ---------------------------------------------------------------------------

def read_all(monkeypatch, ops, inode=1, start=0, max_calls=100):
    """模拟内核一直读到 EOF，返回 [(name, inode)]。"""
    rows = []
    for _ in range(max_calls):
        collector = ReaddirCollector()
        monkeypatch.setattr("pyfuse3.readdir_reply", collector)
        trio.run(ops.readdir, inode, start, object())
        if not collector.rows:
            return rows
        rows.extend((name, ino) for name, _, ino in collector.rows)
        start = collector.rows[-1][1]
    raise AssertionError("readdir 在预期次数内没有结束")


def _many_items(count):
    return [
        {"id": f"file_{i}", "name": f"f{i:03d}.txt", "size": i}
        for i in range(count)
    ]


def test_readdir_replies_first_page_before_fetching_the_rest(monkeypatch):
    """首屏只依赖第一页，不再等整目录拉完（大目录几十秒无输出的问题）。"""
    wrapper = FakeWrapper({"sandbox_root": _many_items(250)})
    ops = make_ops(wrapper)
    monkeypatch.setattr("mcloud_fuse.fuse.fuse_ops.READDIR_FIRST_PAGE", 50)
    monkeypatch.setattr("mcloud_fuse.fuse.fuse_ops.READDIR_PAGE_SIZE", 100)

    collector = ReaddirCollector()
    monkeypatch.setattr("pyfuse3.readdir_reply", collector)
    trio.run(ops.readdir, 1, 0, object())

    assert [name for name, _, _ in collector.rows] == [
        f"f{i:03d}.txt" for i in range(50)
    ]
    assert wrapper.page_calls == [("sandbox_root", 0)], "首屏只允许拉第一页"
    assert not ops.tree.is_directory_loaded(1), "没到 EOF 不能标记为完整加载"

    names = [name for name, _, _ in collector.rows]
    start = collector.rows[-1][1]
    for _ in range(10):
        collector = ReaddirCollector()
        monkeypatch.setattr("pyfuse3.readdir_reply", collector)
        trio.run(ops.readdir, 1, start, object())
        if not collector.rows:
            break
        names.extend(name for name, _, _ in collector.rows)
        start = collector.rows[-1][1]

    assert names == [f"f{i:03d}.txt" for i in range(250)]
    assert len(names) == len(set(names))
    assert wrapper.page_calls == [
        ("sandbox_root", 0),
        ("sandbox_root", 1),
        ("sandbox_root", 2),
    ]
    assert ops.tree.is_directory_loaded(1)


def test_readdir_buffer_full_does_not_fetch_more_pages(monkeypatch):
    """内核缓冲区满了就返回，不能误判成「没有条目」继续拉页。"""
    wrapper = FakeWrapper({"sandbox_root": _many_items(120)})
    ops = make_ops(wrapper)
    monkeypatch.setattr("mcloud_fuse.fuse.fuse_ops.READDIR_FIRST_PAGE", 50)
    monkeypatch.setattr("mcloud_fuse.fuse.fuse_ops.READDIR_PAGE_SIZE", 50)

    def buffer_full(token, name, attrs, next_id):
        return False

    monkeypatch.setattr("pyfuse3.readdir_reply", buffer_full)
    trio.run(ops.readdir, 1, 0, object())

    assert wrapper.page_calls == [("sandbox_root", 0)]
    assert not ops.tree.is_directory_loaded(1)


def test_readdir_reply_limit_paces_without_losing_entries(monkeypatch):
    """一次回调回满上限就先让出，内核再来时从 next_id 继续，不丢不重。"""
    wrapper = FakeWrapper({"sandbox_root": _many_items(5)})
    ops = make_ops(wrapper)
    monkeypatch.setattr("mcloud_fuse.fuse.fuse_ops.READDIR_REPLY_LIMIT", 2)

    rows = read_all(monkeypatch, ops)
    assert [name for name, _ in rows] == [f"f{i:03d}.txt" for i in range(5)]


def test_incremental_populate_defers_reconciliation_until_eof():
    """只拉到一页时，还没确认的旧子节点不能被当成「云端已删除」。"""
    mapper = InodeMapper(root_file_id="root")
    tree = DirectoryTree(mapper=mapper)
    tree.populate_directory(1, [
        {"id": "a", "name": "a.txt"},
        {"id": "b", "name": "b.txt"},
    ])
    tree.mark_directory_stale(1)

    seen_names, seen_inodes = set(), set()
    tree.populate_listing_page(
        1, [{"id": "a", "name": "a.txt"}], seen_names, seen_inodes
    )
    assert mapper.get_by_path("/b.txt") is not None
    assert not tree.is_directory_loaded(1)

    tree.finalize_directory_listing(1, seen_inodes)
    assert mapper.get_by_path("/b.txt") is None
    assert tree.is_directory_loaded(1)


def test_directory_marked_loaded_only_after_last_page(monkeypatch):
    wrapper = FakeWrapper({"sandbox_root": _many_items(120)})
    ops = make_ops(wrapper)
    monkeypatch.setattr("mcloud_fuse.fuse.fuse_ops.READDIR_FIRST_PAGE", 50)
    monkeypatch.setattr("mcloud_fuse.fuse.fuse_ops.READDIR_PAGE_SIZE", 50)

    collector = ReaddirCollector()
    monkeypatch.setattr("pyfuse3.readdir_reply", collector)
    trio.run(ops.readdir, 1, 0, object())
    assert len(collector.rows) == 50
    assert not ops.tree.is_directory_loaded(1)

    rows = read_all(monkeypatch, ops, start=collector.rows[-1][1])
    assert len(rows) == 70
    assert ops.tree.is_directory_loaded(1)


def test_lookup_reuses_pages_already_fetched(monkeypatch):
    """lookup 需要完整名字索引，但不能把 readdir 已拉过的页再拉一遍。"""
    wrapper = FakeWrapper({"sandbox_root": _many_items(120)})
    ops = make_ops(wrapper)
    monkeypatch.setattr("mcloud_fuse.fuse.fuse_ops.READDIR_FIRST_PAGE", 50)
    monkeypatch.setattr("mcloud_fuse.fuse.fuse_ops.READDIR_PAGE_SIZE", 50)

    collector = ReaddirCollector()
    monkeypatch.setattr("pyfuse3.readdir_reply", collector)
    trio.run(ops.readdir, 1, 0, object())

    attrs = trio.run(ops.lookup, 1, b"f119.txt")
    assert attrs.st_ino == ops.mapper.get_by_path("/f119.txt").inode
    assert wrapper.page_calls == [
        ("sandbox_root", 0),
        ("sandbox_root", 1),
        ("sandbox_root", 2),
    ]
    assert ops.tree.is_directory_loaded(1)


def test_duplicate_name_across_pages_kept_once(monkeypatch):
    """同名条目跨页出现时仍然只出一行（POSIX 目录不允许重名）。"""
    items = _many_items(120)
    items.insert(60, {"id": "file_dup", "name": "f000.txt"})
    wrapper = FakeWrapper({"sandbox_root": items})
    ops = make_ops(wrapper)
    monkeypatch.setattr("mcloud_fuse.fuse.fuse_ops.READDIR_FIRST_PAGE", 50)
    monkeypatch.setattr("mcloud_fuse.fuse.fuse_ops.READDIR_PAGE_SIZE", 50)

    rows = read_all(monkeypatch, ops)
    names = [name for name, _ in rows]
    assert names.count("f000.txt") == 1
    assert len(names) == len(set(names)) == 120


def test_legacy_wrapper_without_paging_still_lists_everything(monkeypatch):
    """只有 list_directory 的老 wrapper 退化为单页，行为与旧版一致。"""
    wrapper = LegacyWrapper({"sandbox_root": _many_items(120)})
    ops = make_ops(wrapper)

    rows = read_all(monkeypatch, ops)
    assert len(rows) == 120
    assert wrapper.page_calls == []
    assert wrapper.list_calls == ["sandbox_root"]


class FlakyWrapper(FakeWrapper):
    """第 N 页抛一次错，用来验证半途失败会丢弃列举状态。"""

    def __init__(self, directories, fail_on_page=1):
        super().__init__(directories)
        self.fail_on_page = fail_on_page
        self.failures = 0

    def iter_directory(self, *args, **kwargs):
        for index, page in enumerate(super().iter_directory(*args, **kwargs)):
            if index == self.fail_on_page and self.failures == 0:
                self.failures += 1
                raise OSError("boom")
            yield page


def test_listing_error_drops_partial_state_and_can_retry(monkeypatch):
    wrapper = FlakyWrapper({"sandbox_root": _many_items(120)}, fail_on_page=1)
    ops = make_ops(wrapper)
    monkeypatch.setattr("mcloud_fuse.fuse.fuse_ops.READDIR_FIRST_PAGE", 50)
    monkeypatch.setattr("mcloud_fuse.fuse.fuse_ops.READDIR_PAGE_SIZE", 50)

    collector = ReaddirCollector()
    monkeypatch.setattr("pyfuse3.readdir_reply", collector)
    trio.run(ops.readdir, 1, 0, object())

    with pytest.raises(pyfuse3.FUSEError) as excinfo:
        trio.run(ops.readdir, 1, collector.rows[-1][1], object())
    assert excinfo.value.errno == errno.EIO
    assert ops._listings == {}, "半途失败不能留下一个错位的游标"

    rows = read_all(monkeypatch, ops)
    assert len(rows) == 120
    assert len({name for name, _ in rows}) == 120

