"""一次性 Web 设置页：链接只能用一次、过期、校验与保存。"""

from __future__ import annotations

import http.cookiejar
import json
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from mcloud_fuse import userconfig, webui
from mcloud_fuse.userconfig import UserConfig


def make_config(tmp_path: Path, **changes) -> UserConfig:
    values = {
        "mountpoint": str(tmp_path / "mnt"),
        "cache_dir": str(tmp_path / "cache"),
    }
    values.update(changes)
    return UserConfig(**values)


def make_page(tmp_path: Path, **kwargs) -> webui.SetupPage:
    page = webui.SetupPage(
        make_config(tmp_path),
        link_ttl=kwargs.pop("link_ttl", 30.0),
        **kwargs,
    )
    page.start()
    return page


def new_opener() -> urllib.request.OpenerDirector:
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def get(opener, url: str):
    return opener.open(urllib.request.Request(url))


def open_page(opener, page: webui.SetupPage) -> str:
    """用一次性链接换到会话 cookie，返回页面 HTML。"""
    response = get(opener, page.urls()[0])
    assert response.status == 200
    return response.read().decode("utf-8")


def post(opener, page: webui.SetupPage, path: str, payload, *, header: bool = True):
    headers = {"Content-Type": "application/json"}
    if header:
        headers["X-MCloud-UI"] = "1"
    request = urllib.request.Request(
        f"http://127.0.0.1:{page.port}{path}",
        data=json.dumps(payload).encode(),
        headers=headers,
        method="POST",
    )
    return opener.open(request)


def test_link_is_required_and_single_use(tmp_path: Path):
    page = make_page(tmp_path)
    try:
        opener = new_opener()
        with pytest.raises(urllib.error.HTTPError) as missing:
            get(opener, f"http://127.0.0.1:{page.port}/")
        assert missing.value.code == 403

        with pytest.raises(urllib.error.HTTPError) as wrong:
            get(opener, f"http://127.0.0.1:{page.port}/?token=not-the-token")
        assert wrong.value.code == 403

        assert "<form id=\"form\"" in open_page(opener, page)

        # 同一个链接第二次打开必须失效，哪怕换成新的 cookie 罐
        with pytest.raises(urllib.error.HTTPError) as reuse:
            get(new_opener(), page.urls()[0])
        assert reuse.value.code == 403
    finally:
        page.close()


def test_page_inlines_current_config(tmp_path: Path):
    page = make_page(tmp_path)
    try:
        html = open_page(new_opener(), page)
        assert str(tmp_path / "mnt") in html
        assert str(userconfig.config_path()) in html
        # 页面不引用任何外部资源（NAS 可能没有外网）
        assert "http://" not in html
        assert "<script src" not in html
        assert "<link rel" not in html
    finally:
        page.close()


def test_api_requires_session(tmp_path: Path):
    page = make_page(tmp_path)
    try:
        with pytest.raises(urllib.error.HTTPError) as denied:
            get(new_opener(), f"http://127.0.0.1:{page.port}/api/config")
        assert denied.value.code == 401
    finally:
        page.close()


def test_post_requires_custom_header(tmp_path: Path):
    page = make_page(tmp_path)
    try:
        opener = new_opener()
        open_page(opener, page)
        with pytest.raises(urllib.error.HTTPError) as denied:
            post(opener, page, "/api/config", {"mountpoint": "/tmp/m"}, header=False)
        assert denied.value.code == 403
    finally:
        page.close()


def test_invalid_config_is_rejected(tmp_path: Path):
    page = make_page(tmp_path)
    try:
        opener = new_opener()
        open_page(opener, page)
        with pytest.raises(urllib.error.HTTPError) as bad:
            post(
                opener,
                page,
                "/api/config",
                {"mountpoint": "/tmp/m", "cache_dir": "/tmp/c", "rm_mode": "shred"},
            )
        assert bad.value.code == 400
        assert "rm_mode" in json.loads(bad.value.read())["error"]
    finally:
        page.close()


def test_save_writes_config_and_finishes(tmp_path: Path, monkeypatch):
    target = tmp_path / "config.json"
    monkeypatch.setenv("MCLOUD_CONFIG_FILE", str(target))
    page = make_page(tmp_path)
    try:
        opener = new_opener()
        open_page(opener, page)
        response = post(
            opener,
            page,
            "/api/config",
            {
                "mountpoint": str(tmp_path / "mnt"),
                "cache_dir": str(tmp_path / "cache"),
                "read_timeout": 45,
                "write_timeout": 0,
                "rm_mode": "trash",
                "install_service": False,
            },
        )
        body = json.loads(response.read())
        assert body["ok"] is True
        assert body["config"]["read_timeout"] == 45.0

        result = page.wait()
        assert result.saved is True and result.reason == "saved"
        assert result.config is not None and result.config.rm_mode == "trash"

        saved = userconfig.load(target)
        assert saved is not None
        assert saved.read_timeout == 45.0
        assert saved.write_timeout == 0.0
        assert saved.install_service is False
    finally:
        page.close()


def test_link_expires_without_visitor(tmp_path: Path):
    page = make_page(tmp_path, link_ttl=1.0)
    try:
        result = page.wait()
        assert result.saved is False
        assert result.reason == "expired"
        # 过期后服务已经退出：链接不是 403，而是根本连不上（这正是不常驻）。
        with pytest.raises(urllib.error.URLError):
            get(new_opener(), page.urls()[0])
    finally:
        page.close()


def test_custom_validator_blocks_save(tmp_path: Path):
    page = make_page(tmp_path, validate=lambda cfg: "缓存目录不能放在挂载点里")
    try:
        opener = new_opener()
        open_page(opener, page)
        with pytest.raises(urllib.error.HTTPError) as denied:
            post(
                opener,
                page,
                "/api/config",
                {"mountpoint": str(tmp_path / "mnt"), "cache_dir": str(tmp_path / "cache")},
            )
        assert denied.value.code == 400
        assert "挂载点" in json.loads(denied.value.read())["error"]
    finally:
        page.close()


def test_cancel_finishes_without_saving(tmp_path: Path, monkeypatch):
    target = tmp_path / "config.json"
    monkeypatch.setenv("MCLOUD_CONFIG_FILE", str(target))
    page = make_page(tmp_path)
    try:
        opener = new_opener()
        open_page(opener, page)
        post(opener, page, "/api/cancel", {})
        result = page.wait()
        assert result.saved is False and result.reason == "cancelled"
        assert not target.exists()
    finally:
        page.close()
