import errno
import logging
import os
import stat
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterator, List, Optional

import pyfuse3
import trio

from mcloud_fuse.cache.data_cache import DataCache
from mcloud_fuse.cache.meta_cache import MetaCache
from mcloud_fuse.client.wrapper import (
    CloudItem,
    MCloudAPIException,
    MCloudAuthException,
    MCloudConflictError,
)
from mcloud_fuse.config import (
    IO_READ_TIMEOUT_SEC,
    IO_WRITE_TIMEOUT_SEC,
    QUOTA_CACHE_TTL,
    READDIR_FIRST_PAGE,
    READDIR_MAX_ACTIVE_LISTINGS,
    READDIR_PAGE_SIZE,
    READDIR_REPLY_LIMIT,
    UPLOAD_KEEP_CACHE,
)
from mcloud_fuse.journal import BUILDING
from mcloud_fuse.mapping.id_map import PENDING_FILE_ID_PREFIX, InodeEntry, InodeMapper
from mcloud_fuse.mapping.tree import DirectoryTree

logger = logging.getLogger(__name__)


@dataclass
class _DirectoryListing:
    """一次尚未走完的目录列举：按页拉取，游标结束才算完成。

    同一个目录的 readdir 与 lookup 共享这份状态：谁先触发下一页，另一条路径
    就直接用已经充填好的子节点，不会从第一页重新拉一遍。
    """

    parent_inode: int
    pages: Iterator[List[CloudItem]]
    # 本次列举已经出现过的名字/inode（跨页去重 + 结尾对账）
    seen_names: set = field(default_factory=set)
    seen_inodes: set = field(default_factory=set)
    done: bool = False
    pages_fetched: int = 0
    started_at: float = field(default_factory=time.monotonic)
    # 只在工作线程里持有：一页的网络请求 + 充填是原子的，别的请求最多等一页
    lock: threading.Lock = field(default_factory=threading.Lock)


class MCloudFuseOps(pyfuse3.Operations):
    """
    移动云盘 FUSE 操作回调实现 (pyfuse3.Operations)

    设计要点：
    - readdir / lookup 只使用当前目录自身的 fileId 调 ``list_directory``，
      绝不使用全盘搜索，否则会把整个云盘的条目拍平到当前目录（历史 bug）。
    - 大目录**分片列举**：readdir 拉一页回一页（首屏 100 条），不再等整目录
      拉完才吐第一条；游标走到结尾才做对账清理。``ls`` 仍会读到 EOF，但文件
      管理器/补全能立刻看到内容。
    - 所有阻塞式网络 / 磁盘 I/O 都通过 ``trio.to_thread.run_sync`` 放到工作线程，
      避免阻塞 pyfuse3 的 trio 事件循环。
    - 写入采用写回缓存：write 先落本地暂存文件，release/fsync 时整文件上传。
    - 删除/重命名/移动直接调用 Web API 原语（/file/batchDelete、/file/update、
      /file/batchMove），不再做墓碑或「下载 + 重传」近似。
    """

    def __init__(
        self,
        mapper: InodeMapper,
        tree: DirectoryTree,
        meta_cache: MetaCache,
        data_cache: DataCache,
        wrapper,
    ):
        super().__init__()
        self.mapper = mapper
        self.tree = tree
        self.meta_cache = meta_cache
        self.data_cache = data_cache
        self.wrapper = wrapper

        # 已打开文件句柄 inode -> 本地读缓存 Path（仅写句柄使用，读句柄见 _read_fds）
        self._fh_map: Dict[int, Path] = {}
        # 读句柄 fh -> 已打开的本地 fd。
        # 为什么 open 时就持有 fd：read() 原先每次按路径重新 open，一旦 LRU 淘汰
        # 把该路径删掉（下载另一个文件就可能触发），正在读的文件会突然报 EBADF。
        # 持有 fd 后即使路径被 unlink，数据仍随句柄存活，符合 POSIX 语义。
        # fh 从 2**32 起另行分配：同一 inode 被并发打开多次时，若复用 inode 当 fh，
        # 句柄会互相覆盖、release 还可能关掉别人的 fd。
        self._read_fds: Dict[int, int] = {}
        # 按需读句柄 fh -> file_id（大文件不持有 fd，靠钉住 + 每次按 Range 补齐）
        self._read_lazy: Dict[int, str] = {}
        # 读句柄 fh -> 被钉住的缓存 file_id
        self._read_pins: Dict[int, str] = {}
        self._next_read_fh = 1 << 32
        self._fh_lock = threading.Lock()
        # 写回状态：写句柄 fh -> {inode, key, buffer, dirty, size, ...}。
        # 每个写句柄独占一份暂存与 journal key：同一 inode 允许被并发打开写，
        # 用 inode 当键会让第二个 open 覆盖第一个未提交的内容。
        self._write_state: Dict[int, dict] = {}
        # inode -> 当前打开的写句柄集合（读同一个文件时要能找到在途暂存）
        self._write_handles: Dict[int, set] = {}
        # 正在进行的写回上传：inode -> Event。
        # FUSE 的 release 是异步的，close() 返回时上传可能仍在后台进行；
        # 紧随其后的 open/read/unlink 必须等待它完成，否则会读到占位 fileId。
        self._commit_events: Dict[int, threading.Event] = {}
        # statfs 配额缓存：(到期时间, DiskQuota | None)
        self._quota_cache: Optional[tuple] = None
        self._quota_lock = threading.Lock()
        # 目录 inode -> 尚未列举完的分页状态（见 _DirectoryListing）
        self._listings: Dict[int, _DirectoryListing] = {}
        self._listings_lock = threading.Lock()
        # 单次阻塞 I/O 的硬上限（秒，<=0 关闭）。见 _run_io 与 config 里的说明。
        self._io_read_timeout = IO_READ_TIMEOUT_SEC
        self._io_write_timeout = IO_WRITE_TIMEOUT_SEC

    # ------------------------------------------------------------------
    # 阻塞 I/O 的硬超时 / 写回在途同步
    # ------------------------------------------------------------------

    async def _run_io(self, what: str, timeout: float, func, *args):
        """在工作线程里跑一次阻塞 I/O，并给它一个墙钟上限。

        ``abandon_on_cancel=True`` 是这里的关键：超时后 trio 立刻放手（工作线程
        继续在后台跑完它自己的 requests 超时）。否则 trio 会先等工作线程返回，
        ``fail_after`` 就等于没写，而且那个线程会一直占着工作线程配额，把后面
        所有 FUSE 请求一起拖死——这正是「断线几次后整个挂载点没反应」的样子。

        超时按 EIO 返回：内核不会替应用等，与其无限挂起，不如让 cat/cp 立刻
        看到 Input/output error。
        """
        if timeout is None or timeout <= 0:
            return await trio.to_thread.run_sync(func, *args)
        try:
            with trio.fail_after(timeout):
                return await trio.to_thread.run_sync(
                    func, *args, abandon_on_cancel=True
                )
        except trio.TooSlowError:
            logger.error(
                "%s 超过 %.0f 秒仍未返回，按 EIO 交给应用（底层请求已放弃等待）",
                what, timeout,
            )
            raise pyfuse3.FUSEError(errno.EIO) from None

    async def _wait_inflight_commit(self, inode: int) -> None:
        event = self._commit_events.get(inode)
        if event is not None:
            await self._run_io(
                f"等待 inode={inode} 的写回完成", self._io_write_timeout, event.wait
            )

    # ==================================================================
    # 属性转换
    # ==================================================================

    _TIME_FORMATS = (
        ("%Y%m%d%H%M%S", 14),
        ("%Y-%m-%d %H:%M:%S", 19),
        ("%Y-%m-%dT%H:%M:%S", 19),
    )

    @classmethod
    def _parse_timestamp_ns(cls, raw: str) -> Optional[int]:
        """把云端时间戳解析为纳秒；无法解析时返回 None。"""
        text = str(raw or "").strip()
        if not text:
            return None
        for fmt, width in cls._TIME_FORMATS:
            try:
                moment = time.strptime(text[:width], fmt)
            except (ValueError, OverflowError):
                continue
            try:
                return int(time.mktime(moment) * 1e9)
            except (ValueError, OverflowError):
                return None
        return None

    def _to_attrs(self, entry: InodeEntry) -> pyfuse3.EntryAttributes:
        """助手函数：将内部 InodeEntry 转为 pyfuse3 规范的 EntryAttributes"""
        attrs = pyfuse3.EntryAttributes()
        attrs.st_ino = entry.inode
        attrs.generation = 1
        attrs.entry_timeout = self.meta_cache.ttl
        attrs.attr_timeout = self.meta_cache.ttl

        if entry.is_dir:
            attrs.st_mode = stat.S_IFDIR | 0o755
            attrs.st_nlink = 2
            attrs.st_size = 4096
            attrs.st_blksize = 4096
            attrs.st_blocks = 0
        else:
            attrs.st_mode = stat.S_IFREG | 0o644
            attrs.st_nlink = 1
            attrs.st_size = entry.size
            attrs.st_blksize = 4096
            attrs.st_blocks = (entry.size + 511) // 512
        attrs.st_uid = os.getuid()
        attrs.st_gid = os.getgid()

        now_ns = int(time.time() * 1e9)
        parsed_ns = self._parse_timestamp_ns(entry.updated_at)
        attrs.st_ctime_ns = parsed_ns or now_ns
        attrs.st_mtime_ns = parsed_ns or now_ns
        attrs.st_atime_ns = now_ns

        return attrs

    @staticmethod
    def _entry_name(entry: InodeEntry) -> bytes:
        return entry.path.rstrip("/").rsplit("/", 1)[-1].encode("utf-8")

    @staticmethod
    def _decode_name(name: bytes) -> str:
        return name.decode("utf-8", "surrogateescape")

    # ==================================================================
    # 错误映射
    # ==================================================================

    @staticmethod
    def _to_fuse_error(exc: BaseException) -> pyfuse3.FUSEError:
        """把内部异常映射为合适的 errno，供内核返回给用户态。"""
        if isinstance(exc, pyfuse3.FUSEError):
            return exc
        # 本地写回盘满/只读等 OSError 必须原样透传：应用要看到 ENOSPC 才会
        # 停下或清理，而不是把它当成一个笼统的 EIO 继续重试。
        if isinstance(exc, OSError) and exc.errno in (
            errno.ENOSPC,
            errno.EDQUOT,
            errno.EFBIG,
            errno.EROFS,
        ):
            return pyfuse3.FUSEError(exc.errno)
        if isinstance(exc, MCloudAuthException):
            return pyfuse3.FUSEError(errno.EACCES)
        if isinstance(exc, MCloudConflictError):
            return pyfuse3.FUSEError(errno.ESTALE)
        if isinstance(exc, FileNotFoundError):
            return pyfuse3.FUSEError(errno.ENOENT)
        if isinstance(exc, (PermissionError, IsADirectoryError)):
            return pyfuse3.FUSEError(errno.EACCES)
        if isinstance(exc, NotADirectoryError):
            return pyfuse3.FUSEError(errno.ENOTDIR)
        if isinstance(exc, MCloudAPIException):
            # 优先用后端带回来的结构化信息（HTTP 状态 / 业务码 → errno）
            hint = getattr(exc, "errno_hint", None)
            if hint is not None:
                return pyfuse3.FUSEError(hint)
            # 兼容旧路径：没有结构化信息时退回消息匹配
            message = str(exc)
            if "权限拒绝" in message or "沙箱" in message:
                return pyfuse3.FUSEError(errno.EACCES)
            if "不存在" in message or "not found" in message.lower():
                return pyfuse3.FUSEError(errno.ENOENT)
            if "已存在" in message:
                return pyfuse3.FUSEError(errno.EEXIST)
            return pyfuse3.FUSEError(errno.EIO)
        return pyfuse3.FUSEError(errno.EIO)

    # ==================================================================
    # 目录列举（核心修复点）
    # ==================================================================

    @staticmethod
    def _cloud_items_to_dicts(items) -> list:
        """把 wrapper 返回的 CloudItem 列表转成 DirectoryTree 需要的 dict。"""
        dicts = []
        for item in items:
            if isinstance(item, CloudItem):
                dicts.append({
                    "id": item.file_id,
                    "name": item.name,
                    "isDir": item.is_dir,
                    "size": item.size,
                    "updateTime": item.updated_at,
                })
            else:
                dicts.append(item)
        return dicts

    def _iter_directory_pages(self, file_id: str) -> Iterator[List[CloudItem]]:
        """按页列举目录的迭代器（每次 ``next`` 一次网络请求）。

        优先用 ``iter_directory``（真流式）；只有简单 ``list_directory`` 的老
        wrapper 退化为「一页装下整个目录」，行为与旧版一致。
        """
        iter_pages = getattr(self.wrapper, "iter_directory", None)
        if iter_pages is None:
            return iter([self.wrapper.list_directory(file_id)])
        return iter_pages(
            file_id,
            page_limit=READDIR_PAGE_SIZE,
            first_page_limit=READDIR_FIRST_PAGE,
        )

    # ------------------------------------------------------------------
    # 分页列举状态
    # ------------------------------------------------------------------

    def _get_or_create_listing_sync(self, inode: int) -> Optional[_DirectoryListing]:
        """取该目录尚未列完的状态；目录已完整加载时返回 None。

        不发起网络请求：``iter_directory`` 是生成器，真正的第一页请求要等
        ``_fetch_listing_page_sync`` 里的 ``next()``。
        """
        entry = self.mapper.get_by_inode(inode)
        if entry is None or not entry.is_dir:
            raise pyfuse3.FUSEError(errno.ENOTDIR)
        if self.tree.is_directory_loaded(inode):
            return None
        with self._listings_lock:
            listing = self._listings.get(inode)
            if listing is not None:
                return listing
            if self.tree.is_directory_loaded(inode):
                return None
            listing = _DirectoryListing(
                parent_inode=inode,
                pages=self._iter_directory_pages(entry.file_id),
            )
            self._listings[inode] = listing
            self._prune_listings_locked()
            return listing

    def _prune_listings_locked(self) -> None:
        """只保留最近若干份列举状态；被淘汰的只是「还没拉完」，不是错误。"""
        limit = max(1, READDIR_MAX_ACTIVE_LISTINGS)
        overflow = len(self._listings) - limit
        if overflow <= 0:
            return
        stale = sorted(self._listings.items(), key=lambda item: item[1].started_at)[:overflow]
        for inode, _listing in stale:
            self._listings.pop(inode, None)

    def _drop_listing(
        self, inode: int, listing: Optional[_DirectoryListing] = None
    ) -> None:
        """丢掉列举状态；传入 listing 时只在它仍是当前状态时才丢。"""
        with self._listings_lock:
            current = self._listings.get(inode)
            if current is not None and (listing is None or current is listing):
                self._listings.pop(inode, None)

    def _fetch_listing_page_sync(self, listing: _DirectoryListing) -> bool:
        """[阻塞] 拉下一页并充填目录树。

        返回 False 表示已经到结尾（或目录已不存在）；下一页由下一次 readdir
        触发，而不是在这里一次拉完 —— 这正是首屏能立刻出现的原因。
        """
        with listing.lock:
            if listing.done:
                return False
            parent = self.mapper.get_by_inode(listing.parent_inode)
            if parent is None or not parent.is_dir:
                listing.done = True
                self._drop_listing(listing.parent_inode, listing)
                return False
            try:
                page = next(listing.pages)
            except StopIteration:
                # 游标走到结尾，此时才做「对账清理」：没被任何一页确认的旧
                # 子节点才会被移除。
                self.tree.finalize_directory_listing(
                    listing.parent_inode, listing.seen_inodes
                )
                listing.done = True
                self._drop_listing(listing.parent_inode, listing)
                return False
            listing.pages_fetched += 1
            self.tree.populate_listing_page(
                listing.parent_inode,
                self._cloud_items_to_dicts(page),
                listing.seen_names,
                listing.seen_inodes,
            )
            return True

    async def _fetch_listing_page(self, listing: _DirectoryListing) -> bool:
        """在事件循环里等一页（网络请求在工作线程）。"""
        try:
            return await trio.to_thread.run_sync(self._fetch_listing_page_sync, listing)
        except pyfuse3.FUSEError:
            raise
        except Exception as exc:  # noqa: BLE001 - 统一映射为 errno
            # 半途中止：丢弃状态，下次 readdir 从第一页重新拉并重新对账。
            # 已回给内核的条目不受影响；失败本身要让调用方看到。
            listing.done = True
            self._drop_listing(listing.parent_inode, listing)
            logger.error("列举目录失败 inode=%s: %s", listing.parent_inode, exc)
            raise self._to_fuse_error(exc) from exc

    def _load_directory_sync(self, inode: int) -> list:
        """[阻塞] 把目录拉到游标结尾并返回完整子节点列表。

        供 lookup / unlink / rename 这类需要「名字全集」的路径使用。
        """
        entry = self.mapper.get_by_inode(inode)
        if entry is None or not entry.is_dir:
            raise pyfuse3.FUSEError(errno.ENOTDIR)

        if self.tree.is_directory_loaded(inode):
            return self.tree.get_children(inode)

        listing = self._get_or_create_listing_sync(inode)
        while listing is not None and not listing.done:
            self._fetch_listing_page_sync(listing)
        return self.tree.get_children(inode)

    async def _load_directory(self, inode: int) -> list:
        """在线程中拉取目录，避免阻塞事件循环。"""
        try:
            return await trio.to_thread.run_sync(self._load_directory_sync, inode)
        except pyfuse3.FUSEError:
            raise
        except Exception as exc:  # noqa: BLE001 - 统一映射为 errno
            logger.error("列举目录失败 inode=%s: %s", inode, exc)
            raise self._to_fuse_error(exc) from exc

    def _reply_entries(
        self, token: pyfuse3.ReaddirToken, children: list, start_id: int
    ) -> "tuple[int, bool]":
        """按 inode 升序把目录项写进内核缓冲区。

        返回 ``(回了多少条, 是否必须让出)``。第二个值覆盖两种「不能再写了」的
        情况：内核缓冲区满（``readdir_reply`` 返回 False），或已经回满
        ``READDIR_REPLY_LIMIT`` 条。此时调用方必须返回，等内核带新 offset 再来，
        绝不能误判成「没有条目可回」而去拉下一页。

        children 已按 inode 升序、且目录内名字唯一：用 inode 作 next_id，
        start_id 之后严格递增，保证同一轮列举不重复、不遗漏。
        """
        replied = 0
        for entry in children:
            if entry.inode <= start_id:
                continue
            if replied >= READDIR_REPLY_LIMIT:
                return replied, True
            if not pyfuse3.readdir_reply(
                token, self._entry_name(entry), self._to_attrs(entry), entry.inode
            ):
                return replied, True
            replied += 1
            start_id = entry.inode
        return replied, False

    async def readdir(
        self, inode: int, start_id: int, token: pyfuse3.ReaddirToken
    ) -> None:
        """[FUSE System Call] 列举目录项 (ls)

        增量策略：先把已经充填好的条目回给内核；没有可回的条目时才拉下一页。
        一次回调最多拉一页，所以首屏只需要一页的时间（默认 100 条约 0.5 秒）。
        返回的条目数少于内核缓冲区是合法的：内核会带着新的 offset 再来。
        """
        if self.tree.is_directory_loaded(inode):
            self._reply_entries(token, self.tree.get_children(inode), start_id)
            return

        listing = self._get_or_create_listing_sync(inode)
        if listing is None:
            # 刚好被别的路径（lookup）拉完
            self._reply_entries(token, self.tree.get_children(inode), start_id)
            return

        while True:
            replied, stopped = self._reply_entries(
                token, self.tree.get_children(inode), start_id
            )
            if stopped or replied or listing.done:
                return
            if not await self._fetch_listing_page(listing):
                # 结尾可能由并发的 lookup 触发：再扫一遍，避免把刚充填进来的
                # 条目当成 EOF 漏掉；确实没有新条目时这里是 0，内核收到 EOF。
                self._reply_entries(token, self.tree.get_children(inode), start_id)
                return

    async def opendir(self, inode: int, ctx=None) -> int:
        entry = self.mapper.get_by_inode(inode)
        if not entry or not entry.is_dir:
            raise pyfuse3.FUSEError(errno.ENOTDIR)
        return inode

    async def releasedir(self, fh: int) -> None:
        return None

    def _resolve_child(self, parent_inode: int, name: str) -> Optional[InodeEntry]:
        parent_entry = self.mapper.get_by_inode(parent_inode)
        if parent_entry is None or not parent_entry.is_dir:
            return None
        return self.mapper.get_by_path(self.tree.child_path(parent_entry.path, name))

    async def lookup(
        self, parent_inode: int, name_bytes: bytes, ctx=None
    ) -> pyfuse3.EntryAttributes:
        """[FUSE System Call] 寻找指定父目录下的子节点"""
        name = self._decode_name(name_bytes)
        parent_entry = self.mapper.get_by_inode(parent_inode)
        if not parent_entry or not parent_entry.is_dir:
            raise pyfuse3.FUSEError(errno.ENOENT)

        target_path = self.tree.child_path(parent_entry.path, name)
        entry = self.mapper.get_by_path(target_path)

        if entry is None and not self.tree.is_directory_loaded(parent_inode):
            await self._load_directory(parent_inode)
            entry = self.mapper.get_by_path(target_path)

        if entry is None:
            raise pyfuse3.FUSEError(errno.ENOENT)

        self.meta_cache.put_attr(entry.inode, entry)
        return self._to_attrs(entry)

    # ==================================================================
    # 属性
    # ==================================================================

    async def getattr(self, inode: int, ctx=None) -> pyfuse3.EntryAttributes:
        cached_entry = self.meta_cache.get_attr(inode)
        if cached_entry is not None:
            return self._to_attrs(cached_entry)

        entry = self.mapper.get_by_inode(inode)
        if entry is None:
            raise pyfuse3.FUSEError(errno.ENOENT)

        self.meta_cache.put_attr(inode, entry)
        return self._to_attrs(entry)

    async def access(self, inode: int, mode: int, ctx=None) -> bool:
        if self.mapper.get_by_inode(inode) is None:
            raise pyfuse3.FUSEError(errno.ENOENT)
        return True

    def _quota_sync(self):
        """[阻塞] 取配额，带 60s 缓存；失败返回 None，由调用方回退到估算值。"""
        now = time.monotonic()
        with self._quota_lock:
            cached = self._quota_cache
        if cached is not None and cached[0] > now:
            return cached[1]
        quota = None
        try:
            quota = self.wrapper.quota()
        except Exception as exc:  # noqa: BLE001 - statfs 不能因为配额失败而报错
            logger.warning("获取配额失败，statfs 使用估算值: %s", exc)
        with self._quota_lock:
            self._quota_cache = (now + QUOTA_CACHE_TTL, quota)
        return quota

    async def statfs(self, ctx=None) -> pyfuse3.StatvfsData:
        quota = await trio.to_thread.run_sync(self._quota_sync)
        stats = pyfuse3.StatvfsData()
        block = 4096
        stats.f_bsize = block
        stats.f_frsize = block
        if quota is not None:
            total_bytes = quota.total_mb * 1024 * 1024
            free_bytes = quota.free_mb * 1024 * 1024
            stats.f_blocks = total_bytes // block
            stats.f_bfree = free_bytes // block
            stats.f_bavail = free_bytes // block
        else:
            stats.f_blocks = 1 << 34
            stats.f_bfree = 1 << 33
            stats.f_bavail = 1 << 33
        # 云盘没有 inode 概念，也没有「最多多少个文件」的公开配额。
        # 按 statvfs 约定用 0 表示未知，比编一个 10 亿的假上限诚实。
        stats.f_files = 0
        stats.f_ffree = 0
        stats.f_favail = 0
        stats.f_namemax = 255
        return stats

    # ==================================================================
    # 打开 / 读取 / 写回
    # ==================================================================

    def _alloc_read_fh(self) -> int:
        with self._fh_lock:
            fh = self._next_read_fh
            self._next_read_fh += 1
            return fh

    def _new_write_key(self, inode: int) -> str:
        """每次写打开一条独立的 journal key。

        inode 号跨进程会复用，key 若只由 inode 组成，上一轮残留的 ``.wb`` 与
        journal 记录会被这一轮覆盖（旧内容被接在尾部上传）。
        """
        return f"inode-{inode}-{uuid.uuid4().hex[:10]}"

    def _attach_write_handle(
        self,
        inode: int,
        *,
        key: str,
        buffer_path,
        size: int,
        base_file_id: str,
        base_updated_at: str,
        name: str,
        parent_inode: int,
    ) -> int:
        fh = self._alloc_read_fh()
        self._write_state[fh] = {
            "inode": inode,
            "key": key,
            "buffer": buffer_path,
            "dirty": False,
            "size": size,
            "base_file_id": base_file_id,
            "base_updated_at": base_updated_at,
            "target_dir_inode": parent_inode,
            "name": name,
        }
        self._fh_map[fh] = buffer_path
        with self._fh_lock:
            self._write_handles.setdefault(inode, set()).add(fh)
        return fh

    def _detach_write_handle(self, fh: int) -> Optional[dict]:
        state = self._write_state.get(fh)
        if state is None:
            return None
        inode = int(state["inode"])
        with self._fh_lock:
            fhs = self._write_handles.get(inode)
            if fhs is not None:
                fhs.discard(fh)
                if not fhs:
                    self._write_handles.pop(inode, None)
        return state

    def active_write_keys(self) -> set:
        """仍被写句柄占用的 journal key（关机抢救必须跳过）。"""
        with self._fh_lock:
            handles = [fh for fhs in self._write_handles.values() for fh in fhs]
        return {
            str(self._write_state[fh]["key"])
            for fh in handles
            if fh in self._write_state
        }

    def _write_fhs(self, inode: int) -> list:
        with self._fh_lock:
            return sorted(self._write_handles.get(inode, ()))

    def _drop_write_handle(self, fh: int) -> None:
        self._detach_write_handle(fh)
        self._write_state.pop(fh, None)
        self._fh_map.pop(fh, None)

    def _conflict_base(self, entry: InodeEntry) -> tuple:
        """[阻塞] 取覆盖写基线；拿不到就退回本地缓存值。"""
        if str(entry.file_id).startswith(PENDING_FILE_ID_PREFIX):
            return entry.file_id, ""
        getter = getattr(self.wrapper, "get_item", None)
        if getter is None:
            return entry.file_id, entry.updated_at or ""
        try:
            fresh = getter(entry.file_id)
            return fresh.file_id, fresh.updated_at or ""
        except Exception as exc:  # noqa: BLE001 - 远端不存在/不可读一律按冲突处理
            logger.warning("读取 %s 的远端版本失败，按冲突处理: %s", entry.file_id, exc)
            return entry.file_id, entry.updated_at or "<unavailable>"

    def _open_write_sync(self, inode: int, flags: int, key: str):
        entry = self.mapper.get_by_inode(inode)
        if entry is None:
            raise pyfuse3.FUSEError(errno.ENOENT)
        if entry.is_dir:
            raise pyfuse3.FUSEError(errno.EISDIR)

        name = entry.path.rstrip("/").rsplit("/", 1)[-1]
        parent_entry = self.mapper.get_by_inode(entry.parent_inode)
        target_dir_id = parent_entry.file_id if parent_entry else None
        base_file_id, base_updated_at = self._conflict_base(entry)
        truncate = bool(flags & os.O_TRUNC)
        if truncate:
            buffer_path = self.data_cache.create_write_buffer(
                key,
                target_dir_id=target_dir_id,
                file_name=name,
                base_file_id=base_file_id,
                base_updated_at=base_updated_at,
            )
            size = 0
        else:
            # 复制旧内容到写回暂存期间必须钉住缓存，否则并发的 LRU 淘汰会把源文件删掉
            read_path = self.data_cache.acquire_for_read(entry.file_id, name)
            try:
                buffer_path = self.data_cache.create_write_buffer(
                    key,
                    initial_path=read_path,
                    target_dir_id=target_dir_id,
                    file_name=name,
                    base_file_id=base_file_id,
                    base_updated_at=base_updated_at,
                )
            finally:
                self.data_cache.release_read(entry.file_id)
            size = entry.size
        return buffer_path, size, base_file_id, base_updated_at

    def _open_read_handle_sync(self, inode: int) -> tuple:
        """准备本地文件，返回 ``(fd, 被钉住的 file_id, 按需读的 file_id)``。

        - 默认所有普通文件懒加载：只建一个大小已知的稀疏空壳，不下载内容，
          read 时按 Range 拉取。此时没有 fd，靠钉住保证路径稳定；
        - ``MCLOUD_LAZY_READ=0``（或 ``EAGER_DOWNLOAD_LIMIT>0`` 且文件不够大）时
          才整文件下载/复用缓存，持有 fd（``pread`` 读取）；
        - 未关闭写句柄的暂存文件：直接读它，无需钉住，也没有按需读。
        """
        entry = self.mapper.get_by_inode(inode)
        if entry is None:
            raise pyfuse3.FUSEError(errno.ENOENT)
        if entry.is_dir:
            raise pyfuse3.FUSEError(errno.EISDIR)

        # 若有未关闭的写句柄，直接读它的暂存文件（此时云端还是占位 fileId）
        fhs = self._write_fhs(inode)
        if fhs:
            state = self._write_state.get(fhs[-1])
            if state is not None:
                return os.open(state["buffer"], os.O_RDONLY), None, None

        file_name = entry.path.rstrip("/").rsplit("/", 1)[-1]
        if self.data_cache.should_read_lazily(entry.size):
            # 大文件：不下载，交给 read 按需拉取
            self.data_cache.open_lazy(entry.file_id, file_name, entry.size)
            return None, entry.file_id, entry.file_id

        pinned = entry.file_id
        local_path = self.data_cache.acquire_for_read(pinned, file_name)
        try:
            fd = os.open(local_path, os.O_RDONLY)
        except OSError:
            self.data_cache.release_read(pinned)
            raise
        return fd, pinned, None

    async def open(self, inode: int, flags: int, ctx=None) -> pyfuse3.FileInfo:
        """[FUSE System Call] 打开文件；写模式准备写回缓存。"""
        writable = (flags & os.O_ACCMODE) in (os.O_WRONLY, os.O_RDWR)
        logger.debug("open inode=%s flags=%s writable=%s", inode, flags, writable)
        # close() 后上传可能仍在后台进行，读取前先等它把 fileId 换成真实的
        await self._wait_inflight_commit(inode)
        try:
            if writable:
                key = self._new_write_key(inode)
                buffer_path, size, base_file_id, base_updated_at = await self._run_io(
                    f"准备写回暂存 inode={inode}",
                    self._io_write_timeout,
                    self._open_write_sync,
                    inode,
                    flags,
                    key,
                )
                entry = self.mapper.get_by_inode(inode)
                if entry is None:
                    raise pyfuse3.FUSEError(errno.ENOENT)
                name = entry.path.rstrip("/").rsplit("/", 1)[-1]
                fh = self._attach_write_handle(
                    inode,
                    key=key,
                    buffer_path=buffer_path,
                    size=size,
                    base_file_id=base_file_id,
                    base_updated_at=base_updated_at,
                    name=name,
                    parent_inode=entry.parent_inode,
                )
            else:
                fd, pinned, lazy = await self._run_io(
                    f"准备读句柄 inode={inode}",
                    self._io_read_timeout,
                    self._open_read_handle_sync,
                    inode,
                )
                fh = self._alloc_read_fh()
                if fd is not None:
                    self._read_fds[fh] = fd
                if pinned is not None:
                    self._read_pins[fh] = pinned
                if lazy is not None:
                    self._read_lazy[fh] = lazy
        except pyfuse3.FUSEError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error("打开文件失败 inode=%s: %s", inode, exc)
            raise self._to_fuse_error(exc) from exc

        fi = pyfuse3.FileInfo()
        fi.fh = fh
        fi.keep_cache = False
        return fi

    async def read(self, fh: int, off: int, size: int) -> bytes:
        """[FUSE System Call] 读取文件内容 (Offset & Size)"""
        def _read():
            lazy_file_id = self._read_lazy.get(fh)
            if lazy_file_id is not None:
                # 按需读：先确保这一段落盘，路径可能因升级为完整缓存而变化
                local_path = self.data_cache.ensure_range(lazy_file_id, off, size)
                with open(local_path, "rb") as handle:
                    handle.seek(off)
                    return handle.read(size)

            fd = self._read_fds.get(fh)
            if fd is not None:
                # pread 不改文件偏移，多个并发 read 也不需要加锁
                return os.pread(fd, size, off)
            # 写句柄：直接读写回暂存文件
            buffer_path = self._fh_map.get(fh)
            if buffer_path is None or not buffer_path.exists():
                raise pyfuse3.FUSEError(errno.EBADF)
            with open(buffer_path, "rb") as handle:
                handle.seek(off)
                return handle.read(size)

        try:
            return await self._run_io("读取文件", self._io_read_timeout, _read)
        except pyfuse3.FUSEError:
            raise
        except OSError as exc:
            raise self._to_fuse_error(exc) from exc

    async def write(self, fh: int, off: int, buf: bytes) -> int:
        """[FUSE System Call] 写入文件：先落本地写回暂存文件。"""
        state = self._write_state.get(fh)
        if state is None:
            raise pyfuse3.FUSEError(errno.EBADF)
        inode = int(state["inode"])

        payload = bytes(buf)
        growth = max(0, off + len(payload) - int(state.get("size", 0)))
        try:
            self.data_cache.ensure_write_back_capacity(growth)
        except OSError as exc:
            raise self._to_fuse_error(exc) from exc

        def _write():
            with open(state["buffer"], "r+b") as handle:
                handle.seek(off)
                handle.write(payload)
            state["size"] = max(state["size"], off + len(payload))
            state["dirty"] = True

        try:
            await self._run_io("写入写回暂存", self._io_write_timeout, _write)
        except OSError as exc:
            raise self._to_fuse_error(exc) from exc

        # 让 getattr/ls -l 立即看到新的文件大小
        self.mapper.update_entry(inode, size=state["size"])
        self.meta_cache.invalidate_attr(inode)
        return len(payload)

    async def flush(self, fh: int) -> None:
        """close(2) 之前把脏数据提交一次。

        FUSE 内核会丢弃 ``release`` 的返回值，上传失败只有在 ``flush`` 里抛出
        才能让 ``close(2)`` / ``cp`` / 编辑器看到错误；成功后再 release 就不会重复上传。
        """
        state = self._write_state.get(fh)
        if state is None:
            return
        is_new = str(state.get("base_file_id", "")).startswith(PENDING_FILE_ID_PREFIX)
        if not state.get("dirty") and not is_new:
            return
        await self._commit_write(fh, final=False)

    async def fsync(self, fh: int, datasync: bool) -> None:
        # fsync 只把当前内容推到云端，文件仍可能继续被写：保留写回暂存，不做收尾
        await self._commit_write(fh, final=False)

    async def release(self, fh: int) -> None:
        """[FUSE System Call] 关闭文件：上传（如需要）并把写回暂存收尾为读缓存。"""
        lazy = self._read_lazy.pop(fh, None)
        if lazy is not None:
            # 按需读句柄没有 fd，只需解除钉住（此时才会真正删除被淘汰的部分文件）
            self._read_pins.pop(fh, None)
            self.data_cache.release_read(lazy)
            return

        fd = self._read_fds.pop(fh, None)
        if fd is not None:
            # 读句柄：关掉 fd 并释放对缓存条目的钉住（此时才会真正删除被淘汰的文件）
            pinned = self._read_pins.pop(fh, None)
            try:
                await trio.to_thread.run_sync(os.close, fd)
            except OSError as exc:  # noqa: BLE001 - 关不掉不应让 release 失败
                logger.warning("关闭读句柄 fd=%s 失败: %s", fd, exc)
            if pinned is not None:
                self.data_cache.release_read(pinned)
            return

        state = self._detach_write_handle(fh)
        logger.debug("release fh=%s has_state=%s dirty=%s base=%s",
                     fh, state is not None, state and state.get("dirty"),
                     state and state.get("base_file_id"))
        self._fh_map.pop(fh, None)
        if state is None:
            return
        try:
            await self._commit_write(fh, final=True)
        finally:
            self._write_state.pop(fh, None)

    # ------------------------------------------------------------------
    # 上传实现
    # ------------------------------------------------------------------

    async def _commit_write(self, fh: int, *, final: bool) -> None:
        """把写回暂存上传到云端。

        ``fh`` 是写句柄：每个句柄有自己的暂存与 journal key，因此同一文件被并发
        打开写时不会互相覆盖。

        :param final: True 表示文件已关闭，上传后把暂存改名进读缓存（零拷贝）；
                      False 表示只是 flush/fsync，保留暂存以便继续写入。
        """
        state = self._write_state.get(fh)
        if state is None:
            return
        inode = int(state["inode"])
        logger.debug("commit_write fh=%s inode=%s final=%s dirty=%s base=%s size=%s",
                     fh, inode, final, state["dirty"], state["base_file_id"], state["size"])

        parent_inode = state["target_dir_inode"]
        parent_entry = self.mapper.get_by_inode(parent_inode)
        if parent_entry is None:
            raise pyfuse3.FUSEError(errno.ENOENT)

        key = state["key"]
        file_name = state["name"]
        target_dir_id = parent_entry.file_id
        is_new = str(state["base_file_id"]).startswith(PENDING_FILE_ID_PREFIX)
        need_upload = state["dirty"] or is_new

        if not need_upload and not final:
            return

        # 登记在途事件：release 异步返回后，后续 open/unlink 会等这里完成
        event = threading.Event()
        self._commit_events[inode] = event
        try:
            if need_upload:
                # 先把日志从 building 推到 pending，再标记 uploading：
                # 崩溃恢复才允许补传，并能区分「请求已发出」的歧义状态。
                self.data_cache.mark_write_ready(key)

                def _upload() -> CloudItem:
                    return self.data_cache.upload_write_buffer(
                        key=key,
                        target_dir_id=target_dir_id,
                        file_name=file_name,
                        base_file_id=state.get("base_file_id"),
                        base_updated_at=state.get("base_updated_at"),
                    )

                self.data_cache.mark_write_uploading(key)
                try:
                    item = await self._run_io(
                        f"上传写回文件 {file_name}",
                        self._io_write_timeout,
                        _upload,
                    )
                except Exception as exc:  # noqa: BLE001
                    self.data_cache.mark_write_pending(key, str(exc))
                    logger.error("写回上传失败 inode=%s: %s", inode, exc)
                    raise self._to_fuse_error(exc) from exc

                # 上传已经成功，日志不应再触发一次补传（包括 fsync 后继续写的情况）
                self.data_cache.clear_write_meta(key)
                if item.name != file_name:
                    # 远端在打开后被改过：本地版本已另存为冲突副本，原文件保留
                    logger.warning(
                        "写回冲突: %s 已被远端修改，本地版本另存为 %s",
                        file_name, item.name,
                    )
                    self.data_cache.discard_write_buffer(key)
                    state["dirty"] = False
                    state["conflicted"] = True
                    self.meta_cache.invalidate_readdir(parent_inode)
                    self.tree.mark_directory_stale(parent_inode)
                    return
                # 用真实 fileId 替换占位/旧 fileId，保持 inode 与已打开句柄不变
                old_file_id = state["base_file_id"]
                self.mapper.remap_file_id(old_file_id, item.file_id)
                self.mapper.update_entry(inode, size=state["size"])
                state["base_file_id"] = item.file_id
                state["base_updated_at"] = item.updated_at or ""
                state["dirty"] = False
                if not final:
                    # flush / fsync 之后文件还可能继续写：立刻用新基线重新登记一条
                    # BUILDING 记录。否则日志已清，后续写入崩溃时完全失去追踪
                    # （BUILDING 不会被补传，恢复时标记 lost，符合「半成品不上传」）。
                    self.data_cache.register_write_meta(
                        key,
                        target_dir_id,
                        file_name,
                        base_file_id=item.file_id,
                        base_updated_at=item.updated_at or "",
                        payload_path=state["buffer"],
                        state=BUILDING,
                    )

                # 云端搜索索引可能还没收录新上传的对象，给它一段宽限期
                self.tree.mark_recent(inode)
                self.meta_cache.invalidate_attr(inode)
                self.meta_cache.invalidate_readdir(parent_inode)
                self.tree.mark_directory_stale(parent_inode)
                logger.info(
                    "写回完成: %s -> fileId=%s (%s bytes)", file_name, item.file_id, state["size"]
                )

            if final:
                def _finalize():
                    return self.data_cache.finalize_write_buffer(
                        key=key,
                        file_id=state["base_file_id"],
                        file_name=file_name,
                        keep_local_for_read=UPLOAD_KEEP_CACHE,
                    )

                await self._run_io(
                    f"写回收尾 {file_name}", self._io_write_timeout, _finalize
                )
        finally:
            if self._commit_events.get(inode) is event:
                self._commit_events.pop(inode, None)
            event.set()

    # ==================================================================
    # 创建 / 目录 / 删除 / 重命名 / 截断
    # ==================================================================

    def _new_pending_entry(self, parent_inode: int, name: str) -> InodeEntry:
        parent_entry = self.mapper.get_by_inode(parent_inode)
        if parent_entry is None:
            raise pyfuse3.FUSEError(errno.ENOENT)
        target_path = self.tree.child_path(parent_entry.path, name)
        return self.mapper.allocate_or_update(
            file_id=f"{PENDING_FILE_ID_PREFIX}{uuid.uuid4().hex}",
            path=target_path,
            is_dir=False,
            parent_inode=parent_inode,
            size=0,
        )

    def _prepare_create_sync(self, parent_inode: int, name: str):
        parent_entry = self.mapper.get_by_inode(parent_inode)
        if parent_entry is None or not parent_entry.is_dir:
            raise pyfuse3.FUSEError(errno.ENOTDIR)
        if not name or name in (".", "..") or "/" in name:
            raise pyfuse3.FUSEError(errno.EINVAL)
        if self._resolve_child(parent_inode, name) is not None:
            raise pyfuse3.FUSEError(errno.EEXIST)

        entry = self._new_pending_entry(parent_inode, name)
        key = self._new_write_key(entry.inode)
        buffer_path = self.data_cache.create_write_buffer(
            key,
            target_dir_id=parent_entry.file_id,
            file_name=name,
        )
        return entry, buffer_path, key

    async def create(self, parent_inode, name, mode, flags, ctx=None):
        """[FUSE System Call] 创建普通文件并返回可写句柄。"""
        decoded = self._decode_name(name)
        try:
            entry, buffer_path, key = await trio.to_thread.run_sync(
                self._prepare_create_sync, parent_inode, decoded
            )
        except pyfuse3.FUSEError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise self._to_fuse_error(exc) from exc
        logger.debug(
            "create name=%s inode=%s flags=%s pending=%s",
            decoded, entry.inode, flags, entry.file_id,
        )

        fh = self._attach_write_handle(
            entry.inode,
            key=key,
            buffer_path=buffer_path,
            size=0,
            base_file_id=entry.file_id,
            base_updated_at="",
            name=decoded,
            parent_inode=parent_inode,
        )
        self.tree.mark_recent(entry.inode)
        self.meta_cache.invalidate_readdir(parent_inode)
        self.tree.mark_directory_stale(parent_inode)

        fi = pyfuse3.FileInfo()
        fi.fh = fh
        fi.keep_cache = False
        return fi, self._to_attrs(entry)

    async def mknod(self, parent_inode, name, mode, rdev, ctx=None):
        if not stat.S_ISREG(mode):
            raise pyfuse3.FUSEError(errno.ENOTSUP)
        decoded = self._decode_name(name)
        entry, buffer_path, key = await trio.to_thread.run_sync(
            self._prepare_create_sync, parent_inode, decoded
        )
        fh = self._attach_write_handle(
            entry.inode,
            key=key,
            buffer_path=buffer_path,
            size=0,
            base_file_id=entry.file_id,
            base_updated_at="",
            name=decoded,
            parent_inode=parent_inode,
        )
        self.tree.mark_recent(entry.inode)
        self.meta_cache.invalidate_readdir(parent_inode)
        self.tree.mark_directory_stale(parent_inode)
        # mknod 不返回句柄，立即落一个空文件
        try:
            await self._commit_write(fh, final=True)
        finally:
            self._drop_write_handle(fh)
        return self._to_attrs(entry)

    def _mkdir_sync(self, parent_inode: int, name: str) -> InodeEntry:
        parent_entry = self.mapper.get_by_inode(parent_inode)
        if parent_entry is None or not parent_entry.is_dir:
            raise pyfuse3.FUSEError(errno.ENOTDIR)
        if not name or name in (".", "..") or "/" in name:
            raise pyfuse3.FUSEError(errno.EINVAL)
        if self._resolve_child(parent_inode, name) is not None:
            raise pyfuse3.FUSEError(errno.EEXIST)

        file_id = self.wrapper.create_folder(name, parent_entry.file_id)
        return self.mapper.allocate_or_update(
            file_id=file_id,
            path=self.tree.child_path(parent_entry.path, name),
            is_dir=True,
            parent_inode=parent_inode,
            size=0,
        )

    async def mkdir(self, parent_inode, name, mode, ctx=None):
        decoded = self._decode_name(name)
        try:
            entry = await trio.to_thread.run_sync(self._mkdir_sync, parent_inode, decoded)
        except pyfuse3.FUSEError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise self._to_fuse_error(exc) from exc

        self.tree.mark_recent(entry.inode)
        self.meta_cache.invalidate_readdir(parent_inode)
        self.tree.mark_directory_stale(parent_inode)
        return self._to_attrs(entry)

    def _delete_cloud_sync(self, entry: InodeEntry) -> None:
        """真正删除（默认 /file/batchDelete），不再登记墓碑。

        ``labels`` 让后台失败记录里能写出路径，而不是一串 fileId。
        """
        self.wrapper.delete([entry.file_id], labels={entry.file_id: entry.path})

    async def _delete_entry(self, entry: InodeEntry) -> None:
        parent_inode = entry.parent_inode
        # 若该文件的上传还在后台进行，先等它完成，避免把写回暂存文件删掉
        await self._wait_inflight_commit(entry.inode)
        if str(entry.file_id).startswith(PENDING_FILE_ID_PREFIX):
            # 从未上传成功的新建文件：云端没有对应对象，直接丢弃本地占位
            for fh in self._write_fhs(entry.inode):
                state = self._write_state.get(fh)
                if state is not None:
                    self.data_cache.discard_write_buffer(state["key"])
                self._drop_write_handle(fh)
            self.mapper.remove_by_inode(entry.inode)
            self.meta_cache.invalidate_all_for_inode(entry.inode, parent_inode=parent_inode)
            return
        try:
            await trio.to_thread.run_sync(self._delete_cloud_sync, entry)
        except Exception as exc:  # noqa: BLE001
            raise self._to_fuse_error(exc) from exc
        # 云端已删除，本地节点必须同步摘除；否则 unlink 返回后路径仍然存在
        self.mapper.remove_by_inode(entry.inode)
        self.meta_cache.invalidate_all_for_inode(entry.inode, parent_inode=parent_inode)

    def _resolve_for_delete(self, parent_inode: int, name: str, *, want_dir: bool) -> InodeEntry:
        entry = self._resolve_child(parent_inode, name)
        if entry is None:
            raise pyfuse3.FUSEError(errno.ENOENT)
        if entry.is_dir != want_dir:
            raise pyfuse3.FUSEError(errno.EISDIR if entry.is_dir else errno.ENOTDIR)
        return entry

    async def unlink(self, parent_inode, name, ctx=None) -> None:
        decoded = self._decode_name(name)
        if not self.tree.is_directory_loaded(parent_inode):
            await self._load_directory(parent_inode)
        entry = self._resolve_for_delete(parent_inode, decoded, want_dir=False)
        await self._delete_entry(entry)

    async def rmdir(self, parent_inode, name, ctx=None) -> None:
        decoded = self._decode_name(name)
        entry = self._resolve_for_delete(parent_inode, decoded, want_dir=True)
        children = await self._load_directory(entry.inode)
        if children:
            raise pyfuse3.FUSEError(errno.ENOTEMPTY)
        await self._delete_entry(entry)

    def _rename_sync(
        self, entry: InodeEntry, new_parent: InodeEntry, new_name: str
    ) -> InodeEntry:
        """同目录改名用 /file/update，跨目录用 /file/batchMove；文件与目录同一套。"""
        old_name = entry.path.rstrip("/").rsplit("/", 1)[-1]
        if entry.parent_inode == new_parent.inode:
            self.wrapper.rename(entry.file_id, new_name)
        else:
            self.wrapper.move([entry.file_id], new_parent.file_id)
            if new_name != old_name:
                self.wrapper.rename(entry.file_id, new_name)
        return self.mapper.allocate_or_update(
            file_id=entry.file_id,
            path=self.tree.child_path(new_parent.path, new_name),
            is_dir=entry.is_dir,
            parent_inode=new_parent.inode,
            size=entry.size,
        )

    async def rename(self, parent_inode_old, name_old, parent_inode_new, name_new, flags, ctx=None):
        old_name = self._decode_name(name_old)
        new_name = self._decode_name(name_new)

        if not self.tree.is_directory_loaded(parent_inode_old):
            await self._load_directory(parent_inode_old)
        entry = self._resolve_child(parent_inode_old, old_name)
        if entry is None:
            raise pyfuse3.FUSEError(errno.ENOENT)
        # 刚写完的文件可能还在后台上传，此时 fileId 还是 pending-*，直接 rename 会 EIO
        await self._wait_inflight_commit(entry.inode)

        new_parent = self.mapper.get_by_inode(parent_inode_new)
        if new_parent is None or not new_parent.is_dir:
            raise pyfuse3.FUSEError(errno.ENOTDIR)

        target_existing = self._resolve_child(parent_inode_new, new_name)
        if target_existing is not None and target_existing.inode != entry.inode:
            if target_existing.is_dir and not entry.is_dir:
                raise pyfuse3.FUSEError(errno.EISDIR)
            if entry.is_dir and not target_existing.is_dir:
                raise pyfuse3.FUSEError(errno.ENOTDIR)
            if target_existing.is_dir:
                remaining = await self._load_directory(target_existing.inode)
                if remaining:
                    raise pyfuse3.FUSEError(errno.ENOTEMPTY)
            await self._delete_entry(target_existing)

        try:
            await trio.to_thread.run_sync(self._rename_sync, entry, new_parent, new_name)
        except pyfuse3.FUSEError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise self._to_fuse_error(exc) from exc

        self.meta_cache.invalidate_readdir(parent_inode_old)
        self.meta_cache.invalidate_readdir(parent_inode_new)
        self.tree.mark_directory_stale(parent_inode_old)
        self.tree.mark_directory_stale(parent_inode_new)

    def _truncate_sync(self, inode: int, size: int) -> int:
        """截断文件：把旧内容复制进新的写回暂存，返回它的写句柄。"""
        entry = self.mapper.get_by_inode(inode)
        if entry is None or entry.is_dir:
            raise pyfuse3.FUSEError(errno.EISDIR if entry else errno.ENOENT)
        name = entry.path.rstrip("/").rsplit("/", 1)[-1]
        parent_entry = self.mapper.get_by_inode(entry.parent_inode)
        # 复制旧内容进写回暂存期间钉住缓存，避免并发 LRU 淘汰删掉源文件
        read_path = self.data_cache.acquire_for_read(entry.file_id, name)
        try:
            base_file_id, base_updated_at = self._conflict_base(entry)
            key = self._new_write_key(inode)
            buffer_path = self.data_cache.create_write_buffer(
                key,
                initial_path=read_path,
                target_dir_id=parent_entry.file_id if parent_entry else None,
                file_name=name,
                base_file_id=base_file_id,
                base_updated_at=base_updated_at,
            )
        finally:
            self.data_cache.release_read(entry.file_id)
        self.data_cache.ensure_write_back_capacity(
            max(0, size - buffer_path.stat().st_size)
        )
        with open(buffer_path, "r+b") as handle:
            handle.truncate(size)
        fh = self._attach_write_handle(
            inode,
            key=key,
            buffer_path=buffer_path,
            size=size,
            base_file_id=base_file_id,
            base_updated_at=base_updated_at,
            name=name,
            parent_inode=entry.parent_inode,
        )
        state = self._write_state[fh]
        state["dirty"] = True
        return fh

    async def setattr(self, inode, attr, fields, fh, ctx=None):
        """[FUSE System Call] 处理 truncate(fsize=0) 等属性变更。"""
        entry = self.mapper.get_by_inode(inode)
        if entry is None:
            raise pyfuse3.FUSEError(errno.ENOENT)

        if getattr(fields, "update_size", False):
            new_size = int(attr.st_size)
            state = self._write_state.get(fh)
            if state is None:
                # truncate(path) 没有传句柄时，退回到该 inode 的任一写句柄
                candidates = self._write_fhs(inode)
                if candidates:
                    state = self._write_state.get(candidates[-1])
            if state is not None:
                def _truncate_buffer():
                    self.data_cache.ensure_write_back_capacity(
                        max(0, new_size - int(state.get("size", 0)))
                    )
                    with open(state["buffer"], "r+b") as handle:
                        handle.truncate(new_size)
                    state["size"] = new_size
                    state["dirty"] = True

                try:
                    await trio.to_thread.run_sync(_truncate_buffer)
                except OSError as exc:
                    raise self._to_fuse_error(exc) from exc
            else:
                temp_fh = None
                try:
                    temp_fh = await trio.to_thread.run_sync(
                        self._truncate_sync, inode, new_size
                    )
                    await self._commit_write(temp_fh, final=True)
                except pyfuse3.FUSEError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    raise self._to_fuse_error(exc) from exc
                finally:
                    if temp_fh is not None:
                        self._drop_write_handle(temp_fh)

        # mode/uid/gid/时间戳云盘侧不支持，静默忽略并回读当前属性
        fresh = self.mapper.get_by_inode(inode) or entry
        self.meta_cache.put_attr(inode, fresh)
        return self._to_attrs(fresh)
