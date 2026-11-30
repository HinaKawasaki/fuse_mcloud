"""一次性 Web 设置页：只在 ``mcloud-fuse setup`` 期间活着，不常驻。

为什么是「一次性」而不是一个常驻后台：

- 这个进程手里有云盘凭据、还能改挂载参数；常驻就等于多一个要长期打补丁的
  攻击面，NAS 上尤其不划算；
- 设置本来一年改不了几次，临时起一个只监听回环的小服务，保存完就退出，
  比装一个守护进程干净得多。

安全模型（刻意做窄）：

1. **默认只监听 127.0.0.1**。要跨机器访问必须显式 ``--webui-host 0.0.0.0``，
   并且在终端里给出明确提示；
2. 链接里带 128 位随机 token，默认 **60 秒**内有效，且**只能用一次**；
   用过之后立刻换成 ``HttpOnly; SameSite=Strict`` 的会话 cookie，并且把
   链接 303 到不带 token 的地址（token 不会留在浏览器历史/Referer 里）；
3. 保存成功即停服务；没人打开链接、或者打开后一直不保存，也会自己退出；
4. 只用标准库（``http.server`` + 手写页面），不引第三方依赖，也不需要联网。

令牌（Authorization）**不经过这个页面**：它仍是终端里粘贴/``--token-stdin``
的事——把长期凭据通过一个临时 HTTP 页面传进来，不值得。
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import socket
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Mapping, Optional
from urllib.parse import parse_qs, urlparse

from mcloud_fuse import userconfig
from mcloud_fuse.userconfig import ConfigError, UserConfig

logger = logging.getLogger(__name__)

SESSION_COOKIE = "mcloud_ui"
MAX_BODY_BYTES = 64 * 1024
# 链接默认有效期：用户要的是「60 秒内有效」，够从终端切到浏览器。
DEFAULT_LINK_TTL = 60.0
# 打开页面之后给多久填写：够慢慢改，又不会把一个可写的页面晾一整天。
DEFAULT_SESSION_TIMEOUT = 600.0
# 保存后留给浏览器收响应的窗口，然后停服务。
SHUTDOWN_GRACE_SEC = 0.5


@dataclass
class WebUiResult:
    """一次 Web 设置的结果。"""

    saved: bool
    config: Optional[UserConfig]
    #: saved / expired / timeout / cancelled
    reason: str


def _lan_addresses() -> list[str]:
    """尽力猜出本机的局域网地址，用于 ``0.0.0.0`` 时打印可点的链接。

    只做 UDP ``connect``（不会真的发包），拿不到就退回主机名解析；都失败就
    返回空列表，调用方只打印回环地址。
    """
    addresses: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))  # TEST-NET-1，仅用于选路
            addresses.append(probe.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            address = info[4][0]
            if not isinstance(address, str):
                # AF_INET 的 sockaddr 一定是 (host, port)；这里只是把 typeshed 的
                # 联合类型收窄掉，免得 mypy 报 int 没有 startswith。
                continue
            if address not in addresses and not address.startswith("127."):
                addresses.append(address)
    except OSError:
        pass
    return addresses


class SetupPage:
    """一次性的设置页服务。``start()`` 后由后台线程服务，``wait()`` 阻塞收尾。"""

    def __init__(
        self,
        config: UserConfig,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        link_ttl: float = DEFAULT_LINK_TTL,
        session_timeout: float = DEFAULT_SESSION_TIMEOUT,
        validate: Optional[Callable[[UserConfig], Optional[str]]] = None,
    ):
        self._host = host
        self._link_ttl = max(1.0, float(link_ttl))
        self._session_timeout = max(1.0, float(session_timeout))
        self._validate = validate
        self._lock = threading.Lock()
        self._finished = threading.Event()
        self._link_token = secrets.token_urlsafe(32)
        self._session_token: Optional[str] = None
        self._link_used = False
        self._issued_at = time.monotonic()
        self._session_started_at: Optional[float] = None
        self._result: Optional[WebUiResult] = None
        self._server = ThreadingHTTPServer((host, port), self._make_handler())
        self._server.daemon_threads = True
        self._thread: Optional[threading.Thread] = None
        #: 当前展示 / 最近一次成功保存的配置。
        self.config: UserConfig = config

    # ------------------------------------------------------------- 生命周期

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def link_url(self) -> str:
        """带一次性 token 的访问链接。"""
        return f"http://{self._display_host()}:{self.port}/?token={self._link_token}"

    def urls(self) -> list[str]:
        """所有可尝试的链接（``0.0.0.0`` 时每个网卡一条 + 回环）。"""
        suffix = f":{self.port}/?token={self._link_token}"
        hosts = ["127.0.0.1"] if self._host in ("", "0.0.0.0", "::") else [self._host]
        if self._host in ("0.0.0.0", "::"):
            hosts = [*_lan_addresses(), "127.0.0.1"]
        return [f"http://{h}{suffix}" for h in hosts]

    def _display_host(self) -> str:
        if self._host in ("", "0.0.0.0", "::"):
            addresses = _lan_addresses()
            return addresses[0] if addresses else "127.0.0.1"
        return self._host

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="mcloud-setup-webui", daemon=True
        )
        self._thread.start()

    def wait(self) -> WebUiResult:
        """阻塞到「保存 / 取消 / 链接过期 / 会话超时」之一发生。"""
        while not self._finished.is_set():
            remaining = self._next_deadline()
            if remaining <= 0:
                with self._lock:
                    if self._result is None:
                        expired = not self._link_used
                        self._result = WebUiResult(
                            False, None, "expired" if expired else "timeout"
                        )
                        self._finished.set()
                break
            self._finished.wait(min(remaining, 0.5))
        if self._result is not None and self._result.reason == "saved":
            time.sleep(SHUTDOWN_GRACE_SEC)
        self.close()
        assert self._result is not None
        return self._result

    def close(self) -> None:
        try:
            self._server.shutdown()
        except Exception:  # noqa: BLE001 - 收尾失败不影响已经拿到的结果
            logger.debug("设置页服务关闭失败", exc_info=True)
        finally:
            self._server.server_close()
            if self._thread is not None:
                self._thread.join(timeout=2.0)

    def _next_deadline(self) -> float:
        now = time.monotonic()
        with self._lock:
            if self._session_started_at is None:
                return self._issued_at + self._link_ttl - now
            return self._session_started_at + self._session_timeout - now

    def _finish(self, result: WebUiResult) -> None:
        with self._lock:
            if self._result is not None:
                return
            self._result = result
        self._finished.set()

    # --------------------------------------------------------------- 认证

    def _take_link_token(self, token: str) -> Optional[str]:
        """校验并消费链接 token；成功返回新会话令牌。"""
        with self._lock:
            if self._link_used:
                return None
            if time.monotonic() > self._issued_at + self._link_ttl:
                return None
            if not hmac.compare_digest(token, self._link_token):
                return None
            self._link_used = True
            self._session_token = secrets.token_urlsafe(32)
            self._session_started_at = time.monotonic()
            return self._session_token

    def _session_ok(self, cookie_header: str) -> bool:
        with self._lock:
            expected = self._session_token
        if expected is None:
            return False
        try:
            jar = SimpleCookie()
            jar.load(cookie_header or "")
        except Exception:  # noqa: BLE001 - 畸形 cookie 一律当未登录
            return False
        morsel = jar.get(SESSION_COOKIE)
        return morsel is not None and hmac.compare_digest(morsel.value, expected)

    def _make_handler(self):
        page = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "mcloud-fuse-setup"
            sys_version = ""

            # 访问日志默认打到 stderr，这里压到 debug，别干扰向导输出。
            def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
                logger.debug("[webui] " + fmt, *args)

            # ---------------------------------------------------- 工具

            def _common_headers(self) -> None:
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Content-Type-Options", "nosniff")

            def _send(self, status: int, body: bytes, content_type: str) -> None:
                self.send_response(status)
                self._common_headers()
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _json(self, status: int, payload: Mapping[str, Any]) -> None:
                self._send(
                    status,
                    json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8",
                )

            def _html(self, status: int, text: str) -> None:
                self._send(status, text.encode("utf-8"), "text/html; charset=utf-8")

            def _authed(self) -> bool:
                return page._session_ok(self.headers.get("Cookie", ""))

            # ---------------------------------------------------- 路由

            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 接口
                parsed = urlparse(self.path)
                if parsed.path == "/api/config":
                    if not self._authed():
                        self._json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "未登录"})
                        return
                    self._json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "config": page.config_dict(),
                        },
                    )
                    return
                if parsed.path != "/":
                    self._html(HTTPStatus.NOT_FOUND, _message_page("页面不存在"))
                    return
                if self._authed():
                    self._html(HTTPStatus.OK, render_page(page))
                    return
                token = (parse_qs(parsed.query).get("token") or [""])[0]
                session = page._take_link_token(token) if token else None
                if session is None:
                    self._html(HTTPStatus.FORBIDDEN, _message_page(_denied_text(page)))
                    return
                self.send_response(HTTPStatus.SEE_OTHER)
                self._common_headers()
                self.send_header("Location", "/")
                self.send_header(
                    "Set-Cookie",
                    f"{SESSION_COOKIE}={session}; Path=/; HttpOnly; SameSite=Strict",
                )
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 接口
                parsed = urlparse(self.path)
                if not self._authed():
                    self._json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "未登录"})
                    return
                # SameSite=Strict 之外的又一道闸：跨站表单没法带自定义头。
                if self.headers.get("X-MCloud-UI") != "1":
                    self._json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "缺少请求头"})
                    return
                if parsed.path == "/api/cancel":
                    self._json(HTTPStatus.OK, {"ok": True})
                    page._finish(WebUiResult(False, None, "cancelled"))
                    return
                if parsed.path != "/api/config":
                    self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "页面不存在"})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                if length <= 0 or length > MAX_BODY_BYTES:
                    self._json(
                        HTTPStatus.BAD_REQUEST, {"ok": False, "error": "请求体大小不合法"}
                    )
                    return
                try:
                    payload = json.loads(self.rfile.read(length).decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "不是合法 JSON"})
                    return
                status, body = page.save(payload)
                self._json(status, body)
                if body.get("ok"):
                    page._finish(WebUiResult(True, page.config, "saved"))

        return Handler

    # ------------------------------------------------------------- 业务

    def config_dict(self) -> Dict[str, Any]:
        assert self.config is not None
        return self.config.to_dict()

    def save(self, payload: Any) -> tuple[int, Dict[str, Any]]:
        """校验并保存一份配置；返回 (HTTP 状态, 响应体)。"""
        if not isinstance(payload, Mapping):
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "配置必须是对象"}
        try:
            candidate = UserConfig.from_mapping(payload)
        except ConfigError as exc:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)}
        if self._validate is not None:
            problem = self._validate(candidate)
            if problem:
                return HTTPStatus.BAD_REQUEST, {"ok": False, "error": problem}
        try:
            userconfig.save(candidate)
        except OSError as exc:
            return HTTPStatus.INTERNAL_SERVER_ERROR, {
                "ok": False,
                "error": f"写入配置失败：{exc}",
            }
        self.config = candidate
        return HTTPStatus.OK, {"ok": True, "config": candidate.to_dict()}


def _denied_text(page: SetupPage) -> str:
    if not page._link_used and time.monotonic() > page._issued_at + page._link_ttl:
        return "链接已过期（默认 60 秒）。请回到终端重新运行 mcloud-fuse setup。"
    if page._link_used:
        return "这个链接已经用过了。请回到终端重新运行 mcloud-fuse setup。"
    return "链接无效。请从终端里重新复制完整链接。"


def _message_page(text: str) -> str:
    return (
        "<!doctype html><meta charset=utf-8>"
        '<meta name=viewport content="width=device-width,initial-scale=1">'
        "<title>mcloud-fuse 设置</title>"
        "<style>body{font:16px/1.6 system-ui,-apple-system,'Segoe UI',sans-serif;"
        "max-width:36rem;margin:12vh auto;padding:0 1.2rem;color:#222}"
        "@media(prefers-color-scheme:dark){body{background:#16181d;color:#e6e6e6}}"
        "</style>"
        f"<h1>mcloud-fuse</h1><p>{text}</p>"
    )


def render_page(page: SetupPage) -> str:
    """渲染设置页 HTML：配置以 JSON 内联，保存走 fetch。"""
    config = json.dumps(page.config_dict(), ensure_ascii=False).replace("<", "\\u003c")
    return _PAGE_TEMPLATE.replace("__CONFIG_JSON__", config).replace(
        "__CONFIG_PATH__", str(userconfig.config_path())
    )


def run_setup_page(
    config: UserConfig,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    link_ttl: float = DEFAULT_LINK_TTL,
    session_timeout: float = DEFAULT_SESSION_TIMEOUT,
    validate: Optional[Callable[[UserConfig], Optional[str]]] = None,
    out=print,
) -> WebUiResult:
    """起一个一次性设置页，打印链接，阻塞到保存/过期/取消。"""
    page = SetupPage(
        config,
        host=host,
        port=port,
        link_ttl=link_ttl,
        session_timeout=session_timeout,
        validate=validate,
    )
    page.start()
    urls = page.urls()
    out("")
    out(f"  设置页已启动（{link_ttl:.0f} 秒内有效，用完即止）：")
    for url in urls:
        out(f"    {url}")
    if host in ("0.0.0.0", "::"):
        out("")
        out("  注意：这个链接对同网段的所有人可见即可用；保存后服务立即退出。")
    elif not host.startswith("127.") and host not in ("localhost", "::1"):
        out(f"  注意：监听在 {host}，请确认这个地址只有你能访问。")
    elif os.environ.get("SSH_CONNECTION"):
        # 在 NAS 上通过 SSH 运行是最常见的场景：回环链接在浏览器里打不开。
        out("  你在 SSH 会话里，浏览器直接打不开 127.0.0.1。二选一：")
        out("    · 重新运行并加 --webui-host 0.0.0.0（同网段可访问）")
        out(
            f"    · 在你自己的机器上先建隧道："
            f"ssh -L {page.port}:127.0.0.1:{page.port} <用户>@<这台机器>"
        )
    out("")
    try:
        return page.wait()
    except KeyboardInterrupt:
        page.close()
        return WebUiResult(False, None, "cancelled")


# ------------------------------------------------------------------ 页面

_PAGE_TEMPLATE = """<!doctype html>
<html lang="zh-CN">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>mcloud-fuse 设置</title>
<style>
  :root{color-scheme:light dark}
  *{box-sizing:border-box}
  body{margin:0;padding:2rem 1rem 4rem;font:16px/1.6 system-ui,-apple-system,"Segoe UI",sans-serif;
       background:#f6f7f9;color:#1c1f24}
  main{max-width:46rem;margin:0 auto}
  h1{font-size:1.4rem;margin:0 0 .3rem}
  .sub{color:#5b6472;margin:0 0 1.6rem}
  form{background:#fff;border:1px solid #e3e6ec;border-radius:12px;padding:1.2rem 1.3rem}
  fieldset{border:0;margin:0 0 1.2rem;padding:0}
  legend{font-weight:600;margin-bottom:.6rem;color:#2a3140}
  label{display:block;font-size:.86rem;color:#5b6472;margin:.9rem 0 .25rem}
  input[type=text],input[type=number],select{width:100%;padding:.55rem .7rem;font:inherit;
       border:1px solid #ccd2dc;border-radius:8px;background:#fff;color:inherit}
  input[type=checkbox]{width:1.05rem;height:1.05rem;margin-right:.45rem;vertical-align:-2px}
  .row{display:flex;gap:1rem;flex-wrap:wrap}
  .row>div{flex:1 1 12rem}
  .check{display:flex;align-items:flex-start;margin:.9rem 0 0;font-size:.92rem;color:#2a3140}
  .check span small{display:block;color:#5b6472;font-weight:400}
  .hint{font-size:.8rem;color:#7a8494;margin-top:.2rem}
  .actions{display:flex;gap:.6rem;align-items:center;margin-top:1.4rem}
  button{font:inherit;padding:.55rem 1.1rem;border-radius:8px;border:1px solid #ccd2dc;
       background:#fff;cursor:pointer}
  button.primary{background:#2f6bff;border-color:#2f6bff;color:#fff}
  button:disabled{opacity:.55;cursor:default}
  .msg{margin-top:1rem;font-size:.9rem;min-height:1.4em}
  .msg.err{color:#c0392b}
  .msg.ok{color:#1e7a46}
  footer{margin-top:1.2rem;font-size:.78rem;color:#7a8494;line-height:1.7}
  code{font-size:.92em}
  @media (prefers-color-scheme:dark){
    body{background:#14161a;color:#e7e9ee}
    form{background:#1b1e24;border-color:#2a2f38}
    h1,legend,.check{color:#f0f2f6}
    input[type=text],input[type=number],select{background:#12141a;border-color:#333a45;color:#e7e9ee}
    button{background:#1b1e24;border-color:#333a45;color:#e7e9ee}
    button.primary{background:#4d82ff;border-color:#4d82ff;color:#fff}
  }
</style>
<main>
  <h1>mcloud-fuse 设置</h1>
  <p class="sub">这个页面只在这个进程里活着；保存或超时后服务立即退出，不会常驻。</p>
  <form id="form" autocomplete="off">
    <fieldset>
      <legend>挂载</legend>
      <label for="mountpoint">挂载点（绝对路径）</label>
      <input id="mountpoint" name="mountpoint" type="text" required>
      <label for="root">云盘范围（<code>/</code> 表示整个云盘，或如 <code>/Photos/2026</code>）</label>
      <input id="root" name="root" type="text">
      <label for="cache_dir">缓存目录（不要放在挂载点里面）</label>
      <input id="cache_dir" name="cache_dir" type="text" required>
    </fieldset>

    <fieldset>
      <legend>行为</legend>
      <div class="row">
        <div>
          <label for="rm_mode">删除方式</label>
          <select id="rm_mode" name="rm_mode">
            <option value="delete">永久删除</option>
            <option value="trash">移入回收站</option>
          </select>
        </div>
        <div>
          <label for="conflict">覆盖写冲突</label>
          <select id="conflict" name="conflict">
            <option value="copy">另存冲突副本</option>
            <option value="error">报错（ESTALE）</option>
          </select>
        </div>
      </div>
    </fieldset>

    <fieldset>
      <legend>I/O 超时</legend>
      <div class="row">
        <div>
          <label for="read_timeout">读（秒，0 = 不限制）</label>
          <input id="read_timeout" name="read_timeout" type="number" min="0" step="1">
        </div>
        <div>
          <label for="write_timeout">写 / 关闭（秒，0 = 不限制）</label>
          <input id="write_timeout" name="write_timeout" type="number" min="0" step="1">
        </div>
      </div>
      <p class="hint">网络闪断后不让 cat/cp 无限挂起；超时按 EIO 返回。写超时不会丢数据。</p>
    </fieldset>

    <fieldset>
      <legend>其他</legend>
      <label class="check">
        <input id="allow_other" name="allow_other" type="checkbox">
        <span>本机其他用户只读访问<span><small>需要 /etc/fuse.conf 的 user_allow_other</small></span></span>
      </label>
      <label class="check">
        <input id="install_service" name="install_service" type="checkbox">
        <span>安装为 systemd 用户服务<span><small>登录后自动挂载；保存后由终端继续执行</small></span></span>
      </label>
    </fieldset>

    <div class="actions">
      <button type="submit" class="primary" id="save">保存</button>
      <button type="button" id="cancel">取消</button>
    </div>
    <div class="msg" id="msg" role="status"></div>
  </form>
  <footer>
    配置写入 <code>__CONFIG_PATH__</code>。访问令牌不在这个页面里填写，
    仍需要在终端粘贴（或用 <code>--token-stdin</code>）。
  </footer>
</main>
<script>
const CFG = __CONFIG_JSON__;
const $ = (id) => document.getElementById(id);
function fill(cfg) {
  $('mountpoint').value = cfg.mountpoint || '';
  $('root').value = cfg.root || '/';
  $('cache_dir').value = cfg.cache_dir || '';
  $('rm_mode').value = cfg.rm_mode || 'delete';
  $('conflict').value = cfg.conflict || 'copy';
  $('read_timeout').value = cfg.read_timeout;
  $('write_timeout').value = cfg.write_timeout;
  $('allow_other').checked = !!cfg.allow_other;
  $('install_service').checked = !!cfg.install_service;
}
function collect() {
  return {
    mountpoint: $('mountpoint').value.trim(),
    root: $('root').value.trim() || '/',
    cache_dir: $('cache_dir').value.trim(),
    rm_mode: $('rm_mode').value,
    conflict: $('conflict').value,
    read_timeout: Number($('read_timeout').value || 0),
    write_timeout: Number($('write_timeout').value || 0),
    allow_other: $('allow_other').checked,
    install_service: $('install_service').checked,
  };
}
function show(text, kind) {
  const el = $('msg');
  el.textContent = text;
  el.className = 'msg ' + (kind || '');
}
fill(CFG);
$('form').addEventListener('submit', async (event) => {
  event.preventDefault();
  $('save').disabled = true;
  show('正在保存 ...');
  try {
    const response = await fetch('/api/config', {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-MCloud-UI': '1'},
      body: JSON.stringify(collect()),
    });
    const data = await response.json().catch(() => ({ok: false, error: '响应不是 JSON'}));
    if (!response.ok || !data.ok) {
      show(data.error || ('保存失败：HTTP ' + response.status), 'err');
      $('save').disabled = false;
      return;
    }
    document.querySelector('form').innerHTML =
      '<p class="msg ok">已保存。可以关闭这个页面，回到终端继续。</p>';
  } catch (error) {
    show('保存失败：' + error, 'err');
    $('save').disabled = false;
  }
});
$('cancel').addEventListener('click', async () => {
  try {
    await fetch('/api/cancel', {method: 'POST', headers: {'X-MCloud-UI': '1'}});
  } catch (_) {}
  document.querySelector('form').innerHTML =
    '<p class="msg">已取消，未写入任何配置。可以关闭这个页面。</p>';
});
</script>
</html>
"""
