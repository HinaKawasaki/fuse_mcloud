"""FUSE/缓存层到 Web 后端的适配测试（不需要 pyfuse3 / trio / 网络）。"""

from __future__ import annotations

import base64
import time
from pathlib import Path
from typing import Any, List

import pytest

from mcloud_fuse.client.web139 import WebFile
from mcloud_fuse.client.wrapper import DirectClientWrapper


class FakeAuth:
    class Token:
        @staticmethod
        def is_expired() -> bool:
            return False

    token = Token()


class FakeClient:
    def __init__(self):
        self.auth = FakeAuth()
        self.tree = {
            "/": [
                {"fileId": "d1", "name": "docs", "type": "folder", "size": 0},
                {"fileId": "f1", "name": "a.txt", "type": "file", "size": 3},
            ],
            "d1": [{"fileId": "f2", "name": "b.txt", "type": "file", "size": 5}],
        }
        self.calls: List[Any] = []
        self.updated_at = "2026-10-01T00:00:00+08:00"
        self.upload_kwargs: List[dict] = []
        # 每次 /file/list 请求实际用的 pageSize（第一页可以更小）
        self.page_sizes: List[int] = []

    def iter_file_pages(
        self, parent_id: str = "/", page_size: int = 500, first_page_size=None
    ):
        items = self.tree.get(parent_id, [])
        size = int(first_page_size or page_size)
        index = 0
        while index < len(items):
            self.page_sizes.append(size)
            yield [WebFile.from_api(item, parent_id) for item in items[index : index + size]]
            index += size
            size = page_size

    def iter_files(
        self, parent_id: str = "/", page_size: int = 100, first_page_size=None
    ):
        for page in self.iter_file_pages(parent_id, page_size, first_page_size):
            yield from page

    def find_child(self, parent_id: str, name: str):
        for item in self.tree.get(parent_id, []):
            if item["name"] == name:
                return WebFile.from_api(item, parent_id)
        return None

    def create_folder(self, parent_id, name):
        self.calls.append(("mkdir", parent_id, name))
        return "d2"

    def rename(self, file_id, new_name):
        self.calls.append(("rename", file_id, new_name))

    def move(self, file_ids, to_parent_id):
        self.calls.append(("move", list(file_ids), to_parent_id))

    def delete(self, file_ids, *, permanent=True):
        self.calls.append(("delete", list(file_ids), permanent))

    def get_file(self, file_id):
        return WebFile.from_api(
            {
                "fileId": file_id,
                "name": "x.txt",
                "type": "file",
                "size": 5,
                "updatedAt": self.updated_at,
            },
            "d1",
        )

    def upload_file(self, path, parent_id, name, **kwargs):
        self.calls.append(("upload", Path(path).name, parent_id, name))
        self.upload_kwargs.append(kwargs)
        return "f_new"

    def get_download_url(self, file_id):
        return f"https://cdn/{file_id}"


def make_wrapper() -> DirectClientWrapper:
    return DirectClientWrapper(client=FakeClient())


def test_list_directory_maps_cloud_items():
    wrapper = make_wrapper()
    items = wrapper.list_directory("/")
    assert [(i.file_id, i.name, i.is_dir, i.size) for i in items] == [
        ("d1", "docs", True, 0),
        ("f1", "a.txt", False, 3),
    ]


def test_list_directory_recursive_walks_children():
    wrapper = make_wrapper()
    items = wrapper.list_directory("/", recursive=True)
    assert [i.file_id for i in items] == ["d1", "f1", "f2"]


def test_iter_directory_streams_pages_with_smaller_first_page():
    """增量列举：第一页可以更小，后面按 page_limit 切；页数/条数不丢。"""
    wrapper = make_wrapper()
    wrapper.client.tree["/"] = [
        {"fileId": f"f{i}", "name": f"f{i}.txt", "type": "file", "size": 1}
        for i in range(120)
    ]

    pages = list(wrapper.iter_directory("/", page_limit=50, first_page_limit=10))

    assert [len(page) for page in pages] == [10, 50, 50, 10]
    assert [item.file_id for page in pages for item in page] == [
        f"f{i}" for i in range(120)
    ]
    # 第一页请求 10 条，之后每次 50 条
    assert wrapper.client.page_sizes == [10, 50, 50, 50]


def test_iter_directory_respects_max_items():
    wrapper = make_wrapper()
    wrapper.client.tree["/"] = [
        {"fileId": f"f{i}", "name": f"f{i}.txt", "type": "file", "size": 1}
        for i in range(120)
    ]
    items = [
        item
        for page in wrapper.iter_directory("/", page_limit=50, max_items=60)
        for item in page
    ]
    assert len(items) == 60


def test_find_child_maps_cloud_item():
    wrapper = make_wrapper()
    item = wrapper.find_child("/", "docs")
    assert item is not None and item.file_id == "d1" and item.is_dir
    assert wrapper.find_child("/", "missing") is None


def test_rename_move_delete_delegate_to_web_client():
    wrapper = make_wrapper()
    wrapper.rename("f1", "b.txt")
    wrapper.move(["f1"], "d1")
    wrapper.delete(["f1"])
    assert wrapper.flush_deletes(timeout=5) is True
    assert wrapper.client.calls == [
        ("rename", "f1", "b.txt"),
        ("move", ["f1"], "d1"),
        ("delete", ["f1"], True),
    ]


def test_upload_returns_cloud_item(tmp_path: Path):
    src = tmp_path / "x.bin"
    src.write_bytes(b"hello")
    wrapper = make_wrapper()
    item = wrapper.upload_file(src, "d1", "renamed.bin")
    assert (item.file_id, item.name, item.size, item.parent_id) == (
        "f_new",
        "renamed.bin",
        5,
        "d1",
    )
    assert wrapper.client.calls[-1] == ("upload", "x.bin", "d1", "renamed.bin")


def test_root_is_cloud_root():
    wrapper = make_wrapper()
    assert wrapper.root_file_id == "/"


def test_token_parse_smoke():
    # 保证 wrapper 依赖的 token 解析在测试环境中可用
    from mcloud_fuse.client.web139 import Web139Token

    raw = base64.b64encode(
        f"0:13800000000:p|a|y|{int(time.time() * 1000) + 100000}".encode()
    ).decode()
    token = Web139Token.parse(raw)
    assert token.account == "13800000000"


def test_upload_conflict_copy_renames_local_version(tmp_path: Path):
    src = tmp_path / "x.txt"
    src.write_bytes(b"local")
    wrapper = make_wrapper()
    wrapper.client.updated_at = "2026-10-02T00:00:00+08:00"

    item = wrapper.upload_file(
        src,
        "d1",
        "x.txt",
        expected_file_id="f1",
        expected_updated_at="2026-10-01T00:00:00+08:00",
    )

    assert item.name.startswith("x.txt.conflict-")
    assert wrapper.client.calls[-1][3] == item.name


def test_upload_conflict_error_mode(tmp_path: Path, monkeypatch):
    import mcloud_fuse.client.wrapper as wrapper_mod
    from mcloud_fuse.errors import MCloudConflictError

    src = tmp_path / "x.txt"
    src.write_bytes(b"local")
    wrapper = make_wrapper()
    wrapper.client.updated_at = "2026-10-02T00:00:00+08:00"
    monkeypatch.setattr(wrapper_mod, "CONFLICT_MODE", "error")

    with pytest.raises(MCloudConflictError):
        wrapper.upload_file(
            src,
            "d1",
            "x.txt",
            expected_file_id="f1",
            expected_updated_at="2026-10-01T00:00:00+08:00",
        )


def test_upload_without_conflict_keeps_name(tmp_path: Path):
    src = tmp_path / "x.txt"
    src.write_bytes(b"local")
    wrapper = make_wrapper()
    wrapper.client.updated_at = "2026-10-01T00:00:00+08:00"

    item = wrapper.upload_file(
        src,
        "d1",
        "x.txt",
        expected_file_id="f1",
        expected_updated_at="2026-10-01T00:00:00+08:00",
    )
    assert item.name == "x.txt"


def test_delete_batches_and_hides_immediately():
    wrapper = make_wrapper()
    wrapper.delete(["f1", "f2"])
    # 不等后台：列举必须立刻看不到
    assert all(item.file_id not in ("f1", "f2") for item in wrapper.list_directory("/"))
    assert wrapper.flush_deletes(timeout=5) is True
    delete_calls = [call for call in wrapper.client.calls if call[0] == "delete"]
    assert delete_calls == [("delete", ["f1", "f2"], True)]


# ------------------------------------------------- 后台删除：重试 / 失败可见


class FailingDeleteClient(FakeClient):
    """``delete`` 按给定异常失败；其余行为与 FakeClient 一致。"""

    def __init__(self, exc: BaseException):
        super().__init__()
        self.exc = exc
        self.delete_calls = 0

    def delete(self, file_ids, *, permanent=True):
        self.delete_calls += 1
        self.calls.append(("delete", list(file_ids), permanent))
        raise self.exc


def _no_sleep(monkeypatch):
    import mcloud_fuse.client.wrapper as wrapper_module

    monkeypatch.setattr(wrapper_module.time, "sleep", lambda *_: None)


def test_delete_failure_retries_then_resurfaces_and_records(tmp_path, monkeypatch):
    """批量优先：不阻塞 rm；重试仍失败时对象重新出现，并留下可查记录。"""
    from mcloud_fuse import delete_failures
    from mcloud_fuse.errors import MCloudAPIException

    monkeypatch.setenv("MCLOUD_DELETE_FAILURES_FILE", str(tmp_path / "failures.json"))
    _no_sleep(monkeypatch)
    client = FailingDeleteClient(MCloudAPIException("gateway", status=503))
    wrapper = DirectClientWrapper(client=client)

    wrapper.delete(["f1"], labels={"f1": "/a.txt"})
    assert wrapper.flush_deletes(timeout=5) is True

    assert client.delete_calls == 3, "5xx 应重试 3 次"
    assert any(item.file_id == "f1" for item in wrapper.list_directory("/")), (
        "删除失败后对象必须重新出现在 ls 里"
    )
    failures = delete_failures.load()
    assert len(failures) == 1
    assert failures[0]["file_id"] == "f1"
    assert failures[0]["name"] == "/a.txt"


def test_delete_404_counts_as_success(tmp_path, monkeypatch):
    """对象已经不存在（404）视为删除成功：不重试、不记录、继续隐藏。"""
    from mcloud_fuse import delete_failures
    from mcloud_fuse.client.web139 import Web139Error

    monkeypatch.setenv("MCLOUD_DELETE_FAILURES_FILE", str(tmp_path / "failures.json"))
    _no_sleep(monkeypatch)
    client = FailingDeleteClient(Web139Error("gone", status=404))
    wrapper = DirectClientWrapper(client=client)

    wrapper.delete(["f1"])
    assert wrapper.flush_deletes(timeout=5) is True

    assert client.delete_calls == 1
    assert all(item.file_id != "f1" for item in wrapper.list_directory("/"))
    assert delete_failures.load() == []


def test_delete_403_is_not_retried(tmp_path, monkeypatch):
    from mcloud_fuse import delete_failures
    from mcloud_fuse.errors import MCloudAPIException

    monkeypatch.setenv("MCLOUD_DELETE_FAILURES_FILE", str(tmp_path / "failures.json"))
    _no_sleep(monkeypatch)
    client = FailingDeleteClient(MCloudAPIException("denied", status=403))
    wrapper = DirectClientWrapper(client=client)

    wrapper.delete(["f1"])
    assert wrapper.flush_deletes(timeout=5) is True

    assert client.delete_calls == 1, "403 是确定性失败，不该重试"
    assert any(item.file_id == "f1" for item in wrapper.list_directory("/"))
    assert len(delete_failures.load()) == 1


def test_delete_success_clears_previous_failure(tmp_path, monkeypatch):
    from mcloud_fuse import delete_failures

    monkeypatch.setenv("MCLOUD_DELETE_FAILURES_FILE", str(tmp_path / "failures.json"))
    delete_failures.record([{"file_id": "f1", "name": "/a.txt", "error": "old"}])
    assert len(delete_failures.load()) == 1

    wrapper = make_wrapper()
    wrapper.delete(["f1"])
    assert wrapper.flush_deletes(timeout=5) is True

    assert delete_failures.load() == [], "重试成功后应清掉旧的失败记录"
