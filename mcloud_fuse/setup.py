"""``mcloud-fuse setup``：首次设置向导。

两种形态，共用同一套计划与执行逻辑：

- **TUI**（默认，交互终端）：全屏向导，方向键选择、Esc 返回、q 退出；
- **行模式**（``--no-tui`` / ``--yes`` / 非 TTY）：逐行提问，适合脚本与 CI。

向导只做四类事：导入 token、选挂载点/缓存/云盘范围、写配置、可选安装
``systemd --user`` 服务。不接触账号密码，也不把 token 打印到屏幕或日志。
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

from mcloud_fuse import mountopts, service, token_status, tokens, tui, userconfig
from mcloud_fuse.client.web139 import (
    Web139Auth,
    Web139AuthError,
    Web139Client,
    Web139Error,
    Web139Token,
)
from mcloud_fuse.userconfig import UserConfig

STEP_TOTAL = 9

TOKEN_INSTRUCTIONS = (
    "请先在浏览器里拿到 token：",
    "  1. 打开 https://yun.139.com/ 并确认已登录",
    "  2. 按 F12 → Network → 过滤 file/list → 点任意一条请求",
    "  3. 右侧 Request Headers → 复制 `Authorization: Basic ...` 整行",
    "     （或右键该请求 → Copy → Copy as cURL）",
    "",
    "粘贴到下面，按 Ctrl-D 结束；直接 Ctrl-D 表示跳过。",
)


class StepWarning(Exception):
    """非致命失败：配置已保存，但这一步没成功。"""


@dataclass
class SetupPlan:
    config: UserConfig
    existing_token: Optional[Web139Token] = None
    new_token_basic: Optional[str] = None
    verify_api: bool = True


@dataclass
class StepResult:
    name: str
    ok: bool
    detail: str
    fatal: bool = False


# --------------------------------------------------------------------- 校验


def _is_within(child: str, parent: str) -> bool:
    try:
        Path(child).resolve().relative_to(Path(parent).resolve())
        return True
    except ValueError:
        return False


def validate_mountpoint(value: str) -> Optional[str]:
    """校验并尽可能创建挂载点；需要 root 时把 sudo 命令一起带回来。"""
    plan = mountopts.inspect_mountpoint(value)
    if plan.action == mountopts.CREATE:
        plan = mountopts.create_mountpoint(plan)
    if plan.ok:
        return None
    message = plan.detail
    if plan.fix:
        message += f"\n   修复：{plan.fix}"
    return message


def ensure_share(mountpoint: str, enabled: bool, assume_yes: bool) -> bool:
    """行模式下确认 allow_other 的前置条件；返回最终要不要开启。"""
    if not enabled:
        return False
    target = Path(mountpoint)
    problems = mountopts.share_problems(target)
    blocking = [problem for problem in problems if problem.fatal]
    if blocking:
        for problem in blocking:
            print(f"⚠️  {problem.detail}", file=sys.stderr)
            print(f"   修复：{problem.fix}", file=sys.stderr)
        if (
            sys.stdin.isatty()
            and not assume_yes
            and _confirm("现在执行上面的 sudo 命令", True, False)
        ):
            try:
                subprocess.run(mountopts.enable_user_allow_other_argv(), check=False)
            except OSError as exc:
                print(f"❌ 执行 sudo 失败：{exc}", file=sys.stderr)
        problems = mountopts.share_problems(target)
        if any(problem.fatal for problem in problems):
            print(
                "⚠️  未开启共享访问：先解决上面的前置条件，再重新运行 mcloud-fuse setup。",
                file=sys.stderr,
            )
            return False
    for problem in problems:
        if not problem.fatal:
            print(f"⚠️  {problem.detail}", file=sys.stderr)
            print(f"   修复：{problem.fix}", file=sys.stderr)
    return True


def validate_cache(value: str, mountpoint: str = "") -> Optional[str]:
    if not value.strip():
        return "缓存目录不能为空"
    path = Path(value).expanduser()
    if not path.is_absolute():
        return "请填绝对路径，例如 ~/.cache/mcloud-fuse"
    if mountpoint and (
        _is_within(str(path), mountpoint) or _is_within(mountpoint, str(path))
    ):
        return "缓存目录不能和挂载点互相包含（会导致递归与卸载时误删）"
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return f"无法创建缓存目录：{exc}"
    if not os.access(path, os.R_OK | os.W_OK | os.X_OK):
        return f"{path} 当前用户不可读写"
    return None


def validate_root(value: str) -> Optional[str]:
    text = value.strip() or "/"
    if text == "/":
        return None
    if "\\" in text:
        return "云盘路径请用 / 分隔，例如 /Photos/2026"
    if not text.startswith("/"):
        if "/" in text:
            return "云盘路径必须以 / 开头，例如 /Photos/2026"
        # 兼容旧版直接填 fileId
        return None
    trimmed = text.rstrip("/")
    parts = trimmed.split("/")[1:]
    if not trimmed or not parts or any(part in ("", ".", "..") for part in parts):
        return "云盘路径不能包含空段、. 或 .."
    return None


def _absolute(value: str) -> str:
    return os.path.abspath(os.path.expanduser(value.strip()))


def validate_timeout(text: str) -> Optional[str]:
    """校验向导里手填的超时秒数：非负数字，0 表示不限制。"""
    try:
        value = float(str(text).strip())
    except (TypeError, ValueError):
        return "必须是非负数字（秒），例如 90；0 表示不限制"
    if value != value or value < 0:  # NaN / 负数
        return "必须是非负数字（秒），0 表示不限制"
    return None


# --------------------------------------------------------------- 计划与执行


def load_existing_token() -> Optional[Web139Token]:
    try:
        return Web139Auth.load(path=tokens.default_token_path()).token
    except (Web139AuthError, OSError):
        return None


def parse_token(raw: str) -> Web139Token:
    basic = tokens.extract_basic(raw)
    token = Web139Token.parse(basic)
    if token.is_expired():
        raise Web139AuthError("这个 token 已经过期，请在浏览器里刷新云盘页面后重新复制。")
    return token


def refresh_existing_token(token: Web139Token) -> Web139Token:
    """尝试用续期接口延长已有 token；成功后原子写回 0600 文件。

    只对已有 token 生效：没有 token 时没有任何东西可以续期，必须粘贴。
    续期失败通常意味着接口要求设备指纹，调用方应退回「重新粘贴」。
    """
    auth = Web139Auth(token, path=None)
    refreshed = Web139Client(auth).refresh_token(force=True)
    tokens.save_basic(refreshed.to_basic(), force=False)
    return refreshed


def _save_token_step(plan: SetupPlan) -> str:
    assert plan.new_token_basic is not None
    result = tokens.save_basic(plan.new_token_basic, path=tokens.default_token_path())
    return result.message


def _save_config_step(plan: SetupPlan) -> str:
    path = userconfig.save(plan.config)
    return f"配置已写入 {path}"


def _verify_step(plan: SetupPlan) -> str:
    try:
        client = Web139Client(Web139Auth.load(path=tokens.default_token_path()))
        item = next(iter(client.iter_files("/")), None)
    except (Web139AuthError, Web139Error, OSError) as exc:
        raise StepWarning(f"账号验证失败：{exc}（配置已保存，可稍后运行 mcloud-fuse doctor）") from exc
    suffix = f"（根目录示例：{item.name}）" if item is not None else "（根目录为空）"
    return "根目录可读" + suffix


def _install_service_step(plan: SetupPlan) -> str:
    result = service.install(plan.config)
    if not result.ok:
        raise StepWarning(result.detail)
    return result.detail


def execute(
    plan: SetupPlan,
    on_step: Callable[[str, int, int], None],
) -> List[StepResult]:
    steps: List[Tuple[str, Callable[[SetupPlan], str]]] = []
    if plan.new_token_basic:
        steps.append(("保存 token", _save_token_step))
    steps.append(("写入配置", _save_config_step))
    if plan.verify_api:
        steps.append(("验证账号", _verify_step))
    if plan.config.install_service:
        steps.append(("安装 systemd 用户服务", _install_service_step))

    results: List[StepResult] = []
    for index, (name, function) in enumerate(steps):
        on_step(name, index, len(steps))
        try:
            detail = function(plan)
        except StepWarning as exc:
            results.append(StepResult(name, False, str(exc)))
            continue
        except Exception as exc:  # noqa: BLE001 - 向导必须把异常转成可读结果
            results.append(StepResult(name, False, str(exc), fatal=True))
            break
        results.append(StepResult(name, True, detail))
    return results


# --------------------------------------------------------------------- 行模式


def _ask(prompt: str, default: str, assume_yes: bool) -> str:
    if assume_yes or not sys.stdin.isatty():
        return default
    try:
        answer = input(f"{prompt} [{default}]: ").strip()
    except EOFError:
        return default
    return answer or default


def _confirm(prompt: str, default: bool, assume_yes: bool) -> bool:
    if assume_yes or not sys.stdin.isatty():
        return default
    suffix = "Y/n" if default else "y/N"
    try:
        answer = input(f"{prompt} [{suffix}]: ").strip().lower()
    except EOFError:
        return default
    if not answer:
        return default
    return answer in ("y", "yes", "是")


def _print_token_help() -> None:
    for line in TOKEN_INSTRUCTIONS:
        print(line)


def _read_token_from_stdin() -> str:
    if sys.stdin.isatty():
        _print_token_help()
    return sys.stdin.read()


def _prompt_value(
    label: str,
    default: str,
    validator: Callable[[str], Optional[str]],
    assume_yes: bool,
) -> str:
    while True:
        value = _ask(label, default, assume_yes)
        message = validator(value)
        if message is None:
            return value
        print(f"❌ {message}", file=sys.stderr)
        if assume_yes or not sys.stdin.isatty():
            raise SystemExit(message)


def _acquire_token(plan: SetupPlan, args: argparse.Namespace) -> Optional[int]:
    """确保 ``plan`` 里有可用令牌：成功返回 None，失败返回进程退出码。

    TUI、行模式、WebUI 三条路径共用：WebUI 只负责设置项，令牌始终在终端里
    粘贴（或 ``--token-stdin`` 管道进来），不经过那个临时 HTTP 页面。
    """
    if plan.existing_token is not None:
        print(f"token：{tokens.describe(plan.existing_token)}")
    else:
        print("token：未导入")

    if args.refresh_token:
        if plan.existing_token is None:
            print("⚠️  没有已保存的 token，无法自动续期；请先粘贴。", file=sys.stderr)
        else:
            try:
                refreshed = refresh_existing_token(plan.existing_token)
            except (Web139Error, OSError) as exc:
                print(f"⚠️  自动续期失败：{exc}", file=sys.stderr)
            else:
                plan.new_token_basic = refreshed.to_basic()
                plan.existing_token = refreshed
                print(f"✅ 已自动续期：{tokens.describe(refreshed)}")

    if args.force_token or plan.existing_token is None or plan.existing_token.is_expired():
        if args.token_stdin or sys.stdin.isatty():
            raw = _read_token_from_stdin()
            if raw.strip():
                try:
                    token = parse_token(raw)
                except (ValueError, Web139AuthError) as exc:
                    print(f"❌ {exc}", file=sys.stderr)
                    return 1
                plan.new_token_basic = token.to_basic()
                plan.existing_token = token
                print(f"✅ 已读取 token：{tokens.describe(token)}")
            elif plan.existing_token is None or plan.existing_token.is_expired():
                print("❌ 没有可用的 token。", file=sys.stderr)
                return 1
        else:
            print(
                "❌ 没有可用的 token，且当前不是交互终端。\n"
                "   请先运行 mcloud-fuse setup，或通过 --token-stdin 从标准输入导入。",
                file=sys.stderr,
            )
            return 1
    return None


def run_line(plan: SetupPlan, args: argparse.Namespace) -> int:
    cfg = plan.config
    print("\nmcloud-fuse 首次设置（行模式）\n" + "=" * 40)

    rc = _acquire_token(plan, args)
    if rc is not None:
        return rc

    if not args.yes:
        mountpoint = _prompt_value("挂载点", cfg.mountpoint, validate_mountpoint, args.yes)
        share = _confirm(
            "允许本机其他用户只读访问（allow_other）", cfg.allow_other, args.yes
        )
        root = _prompt_value(
            "云盘路径（/ 表示整个云盘，如 /Photos/2026）", cfg.root, validate_root, args.yes
        )
        cache_dir = _prompt_value(
            "缓存目录",
            cfg.cache_dir,
            lambda value: validate_cache(value, mountpoint),
            args.yes,
        )
        rm_mode = _prompt_value(
            "删除模式 delete/trash",
            cfg.rm_mode,
            lambda value: None if value in ("delete", "trash") else "只能是 delete 或 trash",
            args.yes,
        )
        conflict = _prompt_value(
            "冲突策略 copy/error",
            cfg.conflict,
            lambda value: None if value in ("copy", "error") else "只能是 copy 或 error",
            args.yes,
        )
        read_timeout = _prompt_value(
            "读超时秒数（0 = 不限制）",
            f"{cfg.read_timeout:g}",
            validate_timeout,
            args.yes,
        )
        write_timeout = _prompt_value(
            "写/关闭超时秒数（0 = 不限制）",
            f"{cfg.write_timeout:g}",
            validate_timeout,
            args.yes,
        )
        cfg = cfg.with_changes(
            mountpoint=_absolute(mountpoint),
            root=root,
            cache_dir=_absolute(cache_dir),
            rm_mode=rm_mode,
            conflict=conflict,
            allow_other=share,
            read_timeout=float(read_timeout),
            write_timeout=float(write_timeout),
        )
        if service.available() and not args.no_service:
            cfg = cfg.with_changes(
                install_service=_confirm("安装为 systemd --user 服务", cfg.install_service, args.yes)
            )
        elif args.no_service:
            cfg = cfg.with_changes(install_service=False)
    if not service.available():
        cfg = cfg.with_changes(install_service=False)
    # 统一在这里确认 allow_other 的前置条件：交互终端可以现场 sudo，
    # 非交互（--yes / 管道）缺条件时降级为「仅自己」并打印原因。
    cfg = cfg.with_changes(allow_other=ensure_share(cfg.mountpoint, cfg.allow_other, args.yes))
    plan.config = cfg

    results = execute(plan, lambda name, index, total: print(f"→ [{index + 1}/{total}] {name} ..."))
    print()
    for result in results:
        marker = "✅" if result.ok else ("❌" if result.fatal else "⚠️ ")
        print(f"{marker} {result.name}：{result.detail}")
    print()
    return 0 if not any(result.fatal for result in results) else 1


# ---------------------------------------------------------------------- TUI


class _Wizard:
    def __init__(self, screen: tui.Screen, plan: SetupPlan, force_token: bool):
        self.screen = screen
        self.plan = plan
        self.force_token = force_token

    def run(self) -> SetupPlan:
        if not self.welcome():
            raise tui.Cancelled()
        steps = [
            self.step_token,
            self.step_mountpoint,
            self.step_share,
            self.step_root,
            self.step_cache,
            self.step_rm_mode,
            self.step_conflict,
            self.step_io_timeout,
            self.step_service,
        ]
        index = 0
        while index < len(steps):
            try:
                steps[index]()
                index += 1
            except tui.Back:
                if index == 0:
                    if not self.welcome():
                        raise tui.Cancelled() from None
                else:
                    index -= 1
        while True:
            action = self.review()
            if action == "go":
                return self.plan
            if action == "edit":
                index = 0
                while index < len(steps):
                    try:
                        steps[index]()
                        index += 1
                    except tui.Back:
                        index = max(0, index - 1)
                continue
            raise tui.Cancelled()

    # ------------------------------------------------------------------ 页面

    def welcome(self) -> bool:
        lines = [
            "向导会导入 token、选挂载点/缓存/云盘范围、写配置，",
            "并可选安装 systemd --user 服务（登录后自动挂载）。",
            "",
            "第 2 步可以把挂载点放到 /mnt/mcloud 这类系统目录（用 sudo 创建一次），",
            "第 3 步决定本机其他用户能否只读访问。",
            "",
            "注意：Web 接口是第三方逆向接口，不在厂商授权范围内；",
            "账号风控与接口漂移风险由使用者承担（docs/adr/0002）。",
        ]
        choice = self.screen.menu(
            step=0,
            total=0,
            title="mcloud-fuse 首次设置",
            subtitle="按两次 Ctrl-C 可随时退出；Esc 返回上一步。",
            preamble=lines,
            items=[("开始设置", "大约 1 分钟"), ("退出", "不做任何修改")],
            hint="↑↓ 选择   Enter 确认   q 退出",
            allow_back=False,
        )
        return choice == 0

    def step_token(self) -> None:
        existing = self.plan.existing_token
        valid = existing is not None and not existing.is_expired()
        if existing is not None and not self.force_token:
            actions = []
            items = []
            if valid:
                items.append(("使用已保存的令牌", tokens.describe(existing)))
                actions.append("keep")
            items.append(
                (
                    "尝试自动续期（无需粘贴）",
                    "调用续期接口延长有效期；失败时可以再粘贴新 token",
                )
            )
            actions.append("refresh")
            items.append(("重新粘贴令牌", "从浏览器重新复制 Authorization，或整段 cURL"))
            actions.append("paste")
            choice = self.screen.menu(
                step=1,
                total=STEP_TOTAL,
                title="访问令牌",
                subtitle="令牌等同于账号访问权，只保存在本机 0600 文件里；向导不会显示明文。",
                items=items,
                # 有效 token 默认「使用已保存」；已过期时第一项是「尝试自动续期」，
                # 默认选中它，尽量免去重新进浏览器复制。
                selected=0,
            )
            action = actions[choice]
            if action == "keep":
                return
            if action == "refresh":
                self.screen.progress(
                    step=1,
                    total=STEP_TOTAL,
                    title="访问令牌",
                    label="正在请求续期 ...",
                    done=0,
                )
                try:
                    refreshed = refresh_existing_token(existing)
                except (Web139Error, OSError) as exc:
                    self.screen.message(
                        step=1,
                        total=STEP_TOTAL,
                        title="自动续期失败",
                        lines=[
                            str(exc),
                            "",
                            "续期接口可能要求设备指纹；可以继续粘贴新的 token。",
                        ],
                        kind="err",
                    )
                else:
                    self.plan.new_token_basic = refreshed.to_basic()
                    self.plan.existing_token = refreshed
                    self.screen.message(
                        step=1,
                        total=STEP_TOTAL,
                        title="续期成功",
                        lines=[tokens.describe(refreshed), "", "点击 Enter 继续。"],
                        kind="ok",
                    )
                    return

        while True:
            raw = self.screen.read_pasted(TOKEN_INSTRUCTIONS)
            if not raw.strip():
                if valid:
                    return
                self.screen.message(
                    step=1,
                    total=STEP_TOTAL,
                    title="需要令牌",
                    lines=["没有令牌无法访问云盘。请重新粘贴，或按 q 退出后去浏览器复制。"],
                )
                continue
            try:
                token = parse_token(raw)
            except (ValueError, Web139AuthError) as exc:
                self.screen.message(
                    step=1,
                    total=STEP_TOTAL,
                    title="令牌不可用",
                    lines=[str(exc), "", "请重新复制：Network → file/list → Request Headers → Authorization"],
                    kind="err",
                )
                continue
            self.plan.new_token_basic = token.to_basic()
            self.plan.existing_token = token
            self.screen.message(
                step=1,
                total=STEP_TOTAL,
                title="令牌已读取",
                lines=[tokens.describe(token), "", "点击 Enter 继续。"],
                kind="ok",
            )
            return

    def step_mountpoint(self) -> None:
        default = str(userconfig.default_mountpoint())
        current = self.plan.config.mountpoint
        if current.rstrip("/") == "/mnt/mcloud":
            selected = 1
        elif current == default:
            selected = 0
        else:
            selected = 2
        while True:
            choice = self.screen.menu(
                step=2,
                total=STEP_TOTAL,
                title="挂载点",
                subtitle="云盘内容会出现在这个目录；不存在时会按这里的选项创建。",
                items=[
                    ("家目录（推荐）", f"{default}；只给自己用，不需要 root"),
                    ("系统目录 /mnt/mcloud", "本机所有用户都能进入；需要 sudo 创建一次"),
                    ("自定义路径", "任意绝对路径，例如 /srv/cloud 或 /mnt/data/cloud"),
                ],
                selected=selected,
            )
            if choice == 0:
                value = default
            elif choice == 1:
                value = "/mnt/mcloud"
            else:
                value = self.screen.input(
                    step=2,
                    total=STEP_TOTAL,
                    title="挂载点路径",
                    subtitle="填绝对路径；目录不存在时向导会自动创建。",
                    default=current,
                    note="放到 /mnt、/srv 这类系统目录时，向导会用 sudo 建一次并改成你的属主。",
                )
                value = _absolute(value)
            if self._apply_mountpoint(value):
                return
            selected = 2

    def _apply_mountpoint(self, value: str) -> bool:
        """校验/创建挂载点；需要 root 时给出 sudo 选项而不是一句报错。"""
        while True:
            plan = mountopts.inspect_mountpoint(value)
            if plan.action == mountopts.CREATE:
                plan = mountopts.create_mountpoint(plan)
            if plan.ok:
                self.plan.config = self.plan.config.with_changes(mountpoint=str(plan.path))
                if plan.warnings:
                    self.screen.message(
                        step=2,
                        total=STEP_TOTAL,
                        title="挂载点提示",
                        lines=list(plan.warnings)
                        + ["", "挂载后这些内容会被遮住，但不会被删除。"],
                        kind="warn",
                    )
                return True
            if plan.action == mountopts.BLOCKED:
                self.screen.message(
                    step=2,
                    total=STEP_TOTAL,
                    title="挂载点不可用",
                    lines=[plan.detail] + ([f"可尝试：{plan.fix}"] if plan.fix else []),
                    kind="err",
                )
                return False

            choice = self.screen.menu(
                step=2,
                total=STEP_TOTAL,
                title="需要 root 创建",
                subtitle="只执行一次；之后挂载与卸载都不需要 root。",
                preamble=[plan.detail, "", "将执行：", f"  {plan.fix}"],
                items=[
                    ("用 sudo 创建（会暂时离开界面）", "退出全屏后在正常终端里执行，可能要输密码"),
                    ("我已经手动建好了，重试", "在另一个终端执行上面的命令后选这个"),
                    ("换一个路径", "回到上一步重新选"),
                ],
            )
            if choice == 2:
                return False
            if choice == 1:
                continue
            if not self._run_privileged(
                mountopts.sudo_prepare_argv(plan.path), step=2, title="创建挂载点"
            ):
                continue

    def _run_privileged(self, argv: Sequence[str], *, step: int, title: str) -> bool:
        """暂时退出 curses 执行 sudo：密码提示要回到正常终端。"""
        self.screen.suspend()
        error = ""
        code = 0
        try:
            try:
                code = subprocess.run(list(argv), check=False).returncode
            except OSError as exc:
                error = str(exc)
        finally:
            self.screen.resume()
        if error:
            self.screen.message(
                step=step, total=STEP_TOTAL, title=title, lines=[error], kind="err"
            )
            return False
        if code != 0:
            self.screen.message(
                step=step,
                total=STEP_TOTAL,
                title=title,
                lines=[
                    f"命令退出码 {code}：{' '.join(argv)}",
                    "",
                    "可以自己在终端里执行同一条命令，然后选「重试」。",
                ],
                kind="err",
            )
            return False
        return True

    def step_share(self) -> None:
        cfg = self.plan.config
        choice = self.screen.menu(
            step=3,
            total=STEP_TOTAL,
            title="共享访问",
            subtitle="挂载默认只有你自己能访问；开启后本机其他用户可只读浏览，写入仍被拒绝。",
            items=[
                ("仅自己（推荐）", "不需要 root，也不需要改 /etc/fuse.conf"),
                (
                    "其他本地用户可读（allow_other）",
                    "需要 /etc/fuse.conf 里的 user_allow_other；文件固定 0644、目录 0755",
                ),
            ],
            selected=1 if cfg.allow_other else 0,
        )
        if choice == 0:
            self.plan.config = self.plan.config.with_changes(allow_other=False)
            return

        while not mountopts.user_allow_other_enabled():
            choice = self.screen.menu(
                step=3,
                total=STEP_TOTAL,
                title="还差一步：user_allow_other",
                subtitle="非 root 挂载时，FUSE 只在 /etc/fuse.conf 允许时才接受 allow_other。",
                preamble=[
                    "将执行：",
                    f"  {mountopts.enable_user_allow_other_command()}",
                    "",
                    "只追加一行，不动其它配置。",
                ],
                items=[
                    ("用 sudo 写入（会暂时离开界面）", "sudo 可能要输入密码"),
                    ("我已经手动改好了，重试", "在另一个终端改完再选这个"),
                    ("算了，仅自己访问", "保持默认，不需要 root"),
                ],
            )
            if choice == 2:
                self.plan.config = self.plan.config.with_changes(allow_other=False)
                return
            if choice == 1:
                continue
            if not self._run_privileged(
                mountopts.enable_user_allow_other_argv(), step=3, title="写入 /etc/fuse.conf"
            ):
                continue

        gaps = mountopts.traversal_gaps(Path(self.plan.config.mountpoint))
        if gaps:
            lines = ["这些目录没有 o+x，其他用户在路径解析这一步就会失败：", ""]
            lines.extend(f"  {directory}" for directory in gaps[:3])
            lines.extend(["", "逐条修复："])
            lines.extend(
                f"  {mountopts.traversal_fix_command(directory)}"
                for directory in gaps[:3]
            )
            lines.extend(
                [
                    "",
                    "把家目录改成 o+x 等于让其他用户能穿过它；只想共享云盘的话，",
                    "更稳的做法是把挂载点放到 /mnt/mcloud（向导第 2 步）。",
                ]
            )
            choice = self.screen.menu(
                step=3,
                total=STEP_TOTAL,
                title="其他用户可能进不来",
                items=[
                    ("仍然开启", "挂载会成功，但别人未必看得到"),
                    ("改为仅自己", "最省事；之后可以重新运行 setup"),
                ],
                preamble=lines,
            )
            if choice == 1:
                self.plan.config = self.plan.config.with_changes(allow_other=False)
                return
        self.plan.config = self.plan.config.with_changes(allow_other=True)

    def step_root(self) -> None:
        choice = self.screen.menu(
            step=4,
            total=STEP_TOTAL,
            title="云盘范围",
            subtitle="默认挂载整个云盘。只挂某个目录时，直接填云盘里的路径即可。",
            items=[
                ("整个云盘（推荐）", "根目录显示云盘里的全部文件"),
                ("只挂载某个目录", "例如 /Photos/2026，不用再找 fileId"),
            ],
        )
        if choice == 0:
            self.plan.config = self.plan.config.with_changes(root="/")
            return
        value = self.screen.input(
            step=4,
            total=STEP_TOTAL,
            title="目录路径",
            subtitle="从云盘根开始，以 / 开头；旧版填过的 fileId 也可以继续用。",
            default=self.plan.config.root,
            validator=validate_root,
        )
        self.plan.config = self.plan.config.with_changes(root=value)

    def step_cache(self) -> None:
        note = "读缓存与待上传文件都放这里；写回日志在 ~/.local/state，不会被 tmpfs 清空。"
        try:
            usage = shutil.disk_usage(self.plan.config.cache_dir)
            note += f" 当前可用 {usage.free / (1024 ** 3):.1f} GiB。"
        except OSError:
            pass
        value = self.screen.input(
            step=5,
            total=STEP_TOTAL,
            title="缓存目录",
            subtitle="大文件按需读取与写回上传都依赖它；不要放在挂载点里面。",
            default=self.plan.config.cache_dir,
            note=note,
            validator=lambda text: validate_cache(text, self.plan.config.mountpoint),
        )
        self.plan.config = self.plan.config.with_changes(cache_dir=_absolute(value))

    def step_rm_mode(self) -> None:
        current = self.plan.config.rm_mode
        choice = self.screen.menu(
            step=6,
            total=STEP_TOTAL,
            title="删除方式",
            subtitle="决定 rm / rmdir 的行为。之后可随时修改配置或设 MCLOUD_RM_MODE 覆盖。",
            items=[
                ("永久删除（默认）", "调用 /file/batchDelete，立即释放容量，不能恢复"),
                ("移入回收站", "调用 /recyclebin/batchTrash，可用 mcloud-fuse trash 恢复"),
            ],
            selected=0 if current == "delete" else 1,
        )
        self.plan.config = self.plan.config.with_changes(
            rm_mode="delete" if choice == 0 else "trash"
        )

    def step_conflict(self) -> None:
        current = self.plan.config.conflict
        choice = self.screen.menu(
            step=7,
            total=STEP_TOTAL,
            title="覆盖写冲突",
            subtitle="打开写句柄后会记录远端 updatedAt；提交前发现别人改过时怎么办。",
            items=[
                ("保留冲突副本（默认）", "本地版本另存为 name.conflict-<host>-<ts>，远端原样保留"),
                ("报错并保留写回", "返回 ESTALE，由应用决定是否重试"),
            ],
            selected=0 if current == "copy" else 1,
        )
        self.plan.config = self.plan.config.with_changes(
            conflict="copy" if choice == 0 else "error"
        )

    #: I/O 超时预设：(标题, 说明, (读秒, 写秒))；第三项为 None 表示自定义。
    _IO_PRESETS = (
        ("默认：读 90s / 写 600s", "读略大于 60s 的分片超时，绝大多数网络够用", (90.0, 600.0)),
        ("宽松：读 180s / 写 1800s", "链路差、跨运营商或经常慢速：宁可多等也别误杀", (180.0, 1800.0)),
        ("激进：读 30s / 写 300s", "本机网络很好，想尽快暴露卡住的问题", (30.0, 300.0)),
        ("不限制", "退回旧行为：一直等底层请求自己超时（可能永久卡住）", (0.0, 0.0)),
        ("自定义…", "分别输入读和写的秒数；0 表示不限制", None),
    )

    def step_io_timeout(self) -> None:
        """第 8 步：单次读/写的硬超时。

        断线后半开的 TCP 可能很久都不回包，FUSE 这一侧内核只会一直等，
        表现为 cat/cp 卡死且不报错。超时后按 EIO 返回，让应用看到失败。
        """
        cfg = self.plan.config
        presets = self._IO_PRESETS
        current = (cfg.read_timeout, cfg.write_timeout)
        selected = len(presets) - 1  # 不在预设里就是自定义
        for index, (_label, _detail, values) in enumerate(presets):
            if values is not None and values == current:
                selected = index
                break
        choice = self.screen.menu(
            step=8,
            total=STEP_TOTAL,
            title="I/O 超时",
            subtitle=(
                "网络闪断后不让 cat/cp 无限挂起；超时按 EIO（输入/输出错误）返回。"
                "写超时不会丢数据，仍会留在待传列表里。"
            ),
            items=[(label, detail) for label, detail, _values in presets],
            selected=selected,
        )
        values = presets[choice][2]
        if values is None:
            read_text = self.screen.input(
                step=8,
                total=STEP_TOTAL,
                title="读超时",
                subtitle="单次 open/read 的上限；0 表示不限制。",
                default=f"{cfg.read_timeout:g}",
                validator=validate_timeout,
            )
            write_text = self.screen.input(
                step=8,
                total=STEP_TOTAL,
                title="写 / 关闭超时",
                subtitle="单次 write/flush/close 的上限；0 表示不限制。",
                default=f"{cfg.write_timeout:g}",
                validator=validate_timeout,
            )
            values = (float(read_text), float(write_text))
        self.plan.config = cfg.with_changes(
            read_timeout=values[0], write_timeout=values[1]
        )

    def step_service(self) -> None:
        if not service.available():
            self.plan.config = self.plan.config.with_changes(install_service=False)
            self.screen.message(
                step=9,
                total=STEP_TOTAL,
                title="启动方式",
                lines=["当前环境没有 systemd（或 systemctl），将只保存配置。", "", "之后可手动运行 `mcloud-fuse` 挂载。"],
            )
            return
        choice = self.screen.menu(
            step=9,
            total=STEP_TOTAL,
            title="启动方式",
            subtitle="systemd --user 服务会在登录后自动挂载，不需要 root；挂载点在第 2 步已经建好。",
            items=[
                ("安装为 systemd 用户服务（推荐）", "开机/登录后自动挂载；用 mcloud-fuse status 查看"),
                ("只保存配置", "之后手动运行 mcloud-fuse（前台，Ctrl-C 卸载）"),
            ],
            selected=0 if self.plan.config.install_service else 1,
        )
        self.plan.config = self.plan.config.with_changes(install_service=choice == 0)

    def review(self) -> str:
        cfg = self.plan.config
        token_text = (
            tokens.describe(self.plan.existing_token)
            if self.plan.existing_token is not None
            else "未导入"
        )
        auto = "开启" if token_status.auto_refresh_enabled() else "关闭"
        auto_line = f"{auto}；{token_status.cadence_text()}"
        share_text = (
            "其他本地用户可读（allow_other）" if cfg.allow_other else "仅当前用户"
        )
        lines = [
            f"挂载点    {cfg.mountpoint}",
            f"共享访问  {share_text}",
            f"云盘范围  {'整个云盘' if cfg.root == '/' else cfg.root}",
            f"缓存目录  {cfg.cache_dir}",
            f"删除方式  {'永久删除' if cfg.rm_mode == 'delete' else '移入回收站'}",
            f"冲突策略  {'保留冲突副本' if cfg.conflict == 'copy' else '报错（ESTALE）'}",
            f"I/O 超时  读 {_describe_timeout(cfg.read_timeout)} / 写 {_describe_timeout(cfg.write_timeout)}",
            f"令牌      {token_text}",
            f"自动续期  {auto_line}",
            f"启动方式  {'systemd 用户服务' if cfg.install_service else '仅保存配置，手动挂载'}",
        ]
        self.screen.message(
            step=STEP_TOTAL,
            total=STEP_TOTAL,
            title="确认设置",
            lines=lines,
            hint="确认无误按 Enter 继续",
        )
        try:
            choice = self.screen.menu(
                step=STEP_TOTAL,
                total=STEP_TOTAL,
                title="确认设置",
                subtitle="选“重新配置”回到第一步；Esc 也返回修改。",
                items=[
                    ("开始执行", "保存配置并完成安装"),
                    ("重新配置", "保留当前输入，回到第一步"),
                    ("退出", "不写入任何配置"),
                ],
            )
        except tui.Back:
            return "edit"
        return ("go", "edit", "quit")[choice]


def _run_tui(screen: tui.Screen, plan: SetupPlan, force_token: bool) -> Tuple[SetupPlan, List[StepResult]]:
    wizard = _Wizard(screen, plan, force_token)
    plan = wizard.run()
    def on_step(label: str, index: int, total: int) -> None:
        screen.progress(
            step=STEP_TOTAL,
            total=STEP_TOTAL,
            title="正在完成设置",
            label=label,
            done=index,
        )

    results = execute(plan, on_step)
    fatal = any(result.fatal for result in results)
    lines = []
    for result in results:
        marker = "[OK] " if result.ok else ("[!!] " if result.fatal else "[!]  ")
        lines.append(marker + result.name + "：" + result.detail)
    lines.append("")
    if fatal:
        lines.append("配置未完成，请根据上面的错误重试。")
    elif plan.config.install_service:
        lines.append(f"之后可以： ls {plan.config.mountpoint}")
        if plan.config.allow_other:
            lines.append(f"其他用户（只读）：ls {plan.config.mountpoint}")
        lines.append("查看状态：mcloud-fuse status    卸载：mcloud-fuse unmount")
    else:
        lines.append("手动挂载：mcloud-fuse")
        lines.append(f"挂载后内容在：{plan.config.mountpoint}")
        if plan.config.allow_other:
            lines.append(f"其他用户（只读）：ls {plan.config.mountpoint}")
    screen.message(
        step=STEP_TOTAL,
        total=STEP_TOTAL,
        title="设置完成" if not fatal else "设置未完成",
        lines=lines,
        hint="Enter 退出",
        kind="ok" if not fatal else "err",
        allow_quit=False,
    )
    return plan, results


# --------------------------------------------------------------------- 入口


def _parse_args(argv: Optional[Sequence[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="mcloud-fuse setup",
        description=(
            "首次设置向导：导入 token、写配置、可选安装 systemd 用户服务；"
            "也可以用 --ui web 走一次性网页（不常驻，链接 60 秒内有效）"
        ),
    )
    parser.add_argument("--mountpoint", help="挂载点（默认 ~/mnt/mcloud）")
    parser.add_argument("--root", help="云盘路径（如 /Photos/2026）或旧版 fileId；默认 /")
    parser.add_argument("--cache-dir", help="缓存目录（默认 /tmp/cmcloud-fuse）")
    parser.add_argument("--rm-mode", choices=("delete", "trash"), help="删除语义")
    parser.add_argument("--conflict", choices=("copy", "error"), help="覆盖写冲突策略")
    parser.add_argument(
        "--allow-other",
        dest="allow_other",
        action="store_true",
        default=None,
        help="允许本机其他用户只读访问挂载点（需要 /etc/fuse.conf 的 user_allow_other）",
    )
    parser.add_argument(
        "--no-allow-other",
        dest="allow_other",
        action="store_false",
        help="只允许当前用户访问（默认）",
    )
    parser.add_argument(
        "--read-timeout",
        type=float,
        help="单次读的硬超时（秒），超时按 EIO 返回；0 = 关闭（默认 90）",
    )
    parser.add_argument(
        "--write-timeout",
        type=float,
        help="单次写/close 的硬超时（秒），超时按 EIO 返回；0 = 关闭（默认 600）",
    )
    parser.add_argument(
        "--ui",
        choices=("auto", "tui", "web"),
        default="auto",
        help="设置界面：auto=交互时先问（默认），tui=终端向导，web=一次性设置页",
    )
    parser.add_argument(
        "--webui-host",
        default="127.0.0.1",
        help="设置页监听地址；默认只监听本机，填 0.0.0.0 才允许局域网访问",
    )
    parser.add_argument(
        "--webui-port",
        type=int,
        default=0,
        help="设置页端口；默认 0 = 由内核分配，链接里会带着实际端口",
    )
    parser.add_argument(
        "--webui-ttl",
        type=float,
        default=60.0,
        help="设置页链接的有效期（秒，默认 60）；过期后需重新运行 setup",
    )
    parser.add_argument("--no-service", action="store_true", help="不安装 systemd 用户服务")
    parser.add_argument("--no-check-api", action="store_true", help="跳过账号连通性检查")
    parser.add_argument("--no-tui", action="store_true", help="使用逐行提问，不进入全屏界面")
    parser.add_argument("--yes", "-y", action="store_true", help="全部使用默认值，不提问")
    parser.add_argument(
        "--token-stdin",
        action="store_true",
        help="从标准输入读取 token（cURL / Authorization 行 / 裸 base64）",
    )
    parser.add_argument(
        "--refresh-token",
        action="store_true",
        help="先尝试用续期接口延长已保存的 token，失败再粘贴",
    )
    parser.add_argument("--force-token", action="store_true", help="即使已有有效 token 也重新导入")
    return parser.parse_args(argv)


def _apply_args(base: UserConfig, args: argparse.Namespace) -> UserConfig:
    changes = {}
    if args.mountpoint:
        changes["mountpoint"] = args.mountpoint
    if args.cache_dir:
        changes["cache_dir"] = args.cache_dir
    if args.root:
        changes["root"] = args.root
    if args.rm_mode:
        changes["rm_mode"] = args.rm_mode
    if args.conflict:
        changes["conflict"] = args.conflict
    if args.read_timeout is not None:
        changes["read_timeout"] = args.read_timeout
    if args.write_timeout is not None:
        changes["write_timeout"] = args.write_timeout
    if args.no_service:
        changes["install_service"] = False
    if args.allow_other is not None:
        changes["allow_other"] = args.allow_other
    return base.with_changes(**changes) if changes else base


def _describe_timeout(value: float) -> str:
    """0 在配置里表示「关闭超时」，摘要里要说清楚，别让人以为设成了 0 秒。"""
    return "不限制" if value <= 0 else f"{value:g}s"


def _validate_web_config(config: UserConfig) -> Optional[str]:
    """WebUI 保存前的额外校验：缓存目录与挂载点不能互相包含。"""
    return validate_cache(config.cache_dir, config.mountpoint)


def _choose_ui() -> str:
    """交互地问一次用 TUI 还是 WebUI；返回 tui / web / web-lan。"""
    print()
    print("用哪种界面完成设置？")
    print("  1) 终端向导（TUI，方向键操作，本机直接可用）")
    print("  2) 浏览器 · 仅本机（一次性链接，60 秒内有效）")
    print("  3) 浏览器 · 局域网（从别的机器/手机打开；同网段拿到链接即可改设置）")
    try:
        answer = input("选择 [1]: ").strip().lower()
    except EOFError:
        return "tui"
    if answer in ("2", "web", "浏览器"):
        return "web"
    if answer in ("3", "lan", "局域网"):
        return "web-lan"
    return "tui"


def _run_web(plan: SetupPlan, args: argparse.Namespace) -> int:
    """走一次性 Web 设置页：保存配置 → 终端补令牌 → 执行剩余步骤。"""
    from mcloud_fuse import webui

    try:
        result = webui.run_setup_page(
            plan.config,
            host=args.webui_host,
            port=args.webui_port,
            link_ttl=args.webui_ttl,
            validate=_validate_web_config,
        )
    except OSError as exc:
        print(f"❌ 无法启动设置页（{args.webui_host}:{args.webui_port}）：{exc}", file=sys.stderr)
        print("   可以改用终端向导：mcloud-fuse setup", file=sys.stderr)
        return 1

    if result.reason == "cancelled":
        print("已取消，未做任何修改。")
        return 130
    if not result.saved or result.config is None:
        if result.reason == "expired":
            print("❌ 链接已过期（默认 60 秒），配置未改动。重新运行 mcloud-fuse setup 即可。")
        else:
            print("❌ 等待超时，配置未改动。重新运行 mcloud-fuse setup 即可。")
        return 1

    plan.config = result.config
    print(f"✅ 配置已写入：{userconfig.config_path()}")
    print()

    rc = _acquire_token(plan, args)
    if rc is not None:
        return rc

    plan.config = plan.config.with_changes(
        allow_other=ensure_share(
            plan.config.mountpoint, plan.config.allow_other, args.yes
        )
    )
    results = execute(
        plan, lambda name, index, total: print(f"→ [{index + 1}/{total}] {name} ...")
    )
    _print_summary(plan, results)
    return 0 if not any(item.fatal for item in results) else 1


def _print_summary(plan: SetupPlan, results: Sequence[StepResult]) -> None:
    print()
    print("=" * 40)
    for result in results:
        marker = "OK " if result.ok else ("ERR" if result.fatal else "WARN")
        print(f"[{marker}] {result.name}：{result.detail}")
    print(f"配置：{userconfig.config_path()}")
    print(f"挂载点：{plan.config.mountpoint}")
    print(f"共享访问：{mountopts.describe_share(plan.config.allow_other)}")
    print(
        "I/O 超时：读 "
        f"{_describe_timeout(plan.config.read_timeout)}，写 "
        f"{_describe_timeout(plan.config.write_timeout)}"
    )
    if plan.config.install_service:
        print("查看状态：mcloud-fuse status")
    else:
        print("手动挂载：mcloud-fuse")


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    try:
        base = userconfig.load() or UserConfig()
    except userconfig.ConfigError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        print("   可以删掉配置文件后重新运行 mcloud-fuse setup。", file=sys.stderr)
        return 1

    try:
        base = _apply_args(base, args)
    except userconfig.ConfigError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1

    plan = SetupPlan(
        config=base,
        existing_token=load_existing_token(),
        verify_api=not args.no_check_api,
    )

    if args.token_stdin:
        raw = sys.stdin.read()
        if raw.strip():
            try:
                token = parse_token(raw)
            except (ValueError, Web139AuthError) as exc:
                print(f"❌ {exc}", file=sys.stderr)
                return 1
            plan.new_token_basic = token.to_basic()
            plan.existing_token = token

    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    use_tui = not args.no_tui and not args.yes and interactive

    ui = args.ui
    if ui == "auto":
        # 非交互（--yes / 管道）不问：保持原来的行模式，免得脚本被菜单卡住。
        ui = "tui" if not use_tui else _choose_ui()
    if ui == "web-lan":
        args.webui_host = "0.0.0.0"
        ui = "web"
    if ui == "web":
        return _run_web(plan, args)
    if not use_tui:
        return run_line(plan, args)

    try:
        plan, results = tui.run(lambda screen: _run_tui(screen, plan, args.force_token))
    except tui.TuiUnavailable as exc:
        print(f"⚠️  {exc}，改用行模式。", file=sys.stderr)
        return run_line(plan, args)
    except tui.Cancelled:
        print("已取消，未做任何修改。")
        return 130

    _print_summary(plan, results)
    return 0 if not any(result.fatal for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
