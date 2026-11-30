import logging
import threading
import time
from typing import Dict, Iterable, List, Optional, Set

from mcloud_fuse.config import HYDRATE_DIR_NAME, TRASH_BIN_DIR_NAME
from mcloud_fuse.mapping.id_map import PENDING_FILE_ID_PREFIX, InodeEntry, InodeMapper

logger = logging.getLogger(__name__)

# 内部系统目录：不出现在任何一层目录列表里
# - .TrashBin    历史遗留的回收站目录（仅 MCLOUD_TRASH_COPY=1 的旧行为会写入）
# - .MCloudHydrate 挂载云盘根时，沙箱外文件的懒搬运暂存目录
HIDDEN_DIR_NAMES = frozenset({TRASH_BIN_DIR_NAME, HYDRATE_DIR_NAME})

# 云盘 search 索引是最终一致的：新建的对象往往几秒内查不到。
# 这段时间内即使云端列举没返回它，也必须保留在本地树里，否则刚建好的
# 目录/文件会被下一次 ls 的“对账清理”误删。
RECENT_GRACE_SEC = 300.0


class DirectoryTree:
    """
    内存目录树管理器：
    1. 协调 CloudItem 数据的解析与 InodeMapper 的注册
    2. 保证“同一目录内名字唯一”这一 POSIX 硬约束，避免 readdir 吐出重复项
    3. 为新建对象提供极短的本地宽限期
    4. 支持按页增量充填：拉一页登记一页，游标结束才做对账
    """

    def __init__(
        self,
        mapper: InodeMapper,
        recent_grace_sec: float = RECENT_GRACE_SEC,
    ):
        self.mapper = mapper
        # 记录已加载/已同步过的目录 inode 集合，避免重复拉取
        self._loaded_dir_inodes: set = set()
        # 新建对象 inode -> 创建时间戳（索引宽限期）
        self._recent: Dict[int, float] = {}
        self.recent_grace_sec = float(recent_grace_sec)
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # 新建对象宽限期
    # ------------------------------------------------------------------

    def mark_recent(self, inode: int) -> None:
        """标记该节点是刚新建的，云端索引可能还没收录。"""
        with self._lock:
            self._recent[inode] = time.monotonic()

    def clear_recent(self, inode: int) -> None:
        with self._lock:
            self._recent.pop(inode, None)

    def is_recent(self, inode: int) -> bool:
        with self._lock:
            created = self._recent.get(inode)
            if created is None:
                return False
            if time.monotonic() - created > self.recent_grace_sec:
                self._recent.pop(inode, None)
                return False
            return True

    # ------------------------------------------------------------------
    # 路径拼接
    # ------------------------------------------------------------------

    @staticmethod
    def child_path(parent_path: str, name: str) -> str:
        """拼接父目录本地路径与子项名，得到规范化的子路径。"""
        if parent_path == "/":
            return f"/{name}"
        return f"{parent_path.rstrip('/')}/{name}"

    # ------------------------------------------------------------------
    # 目录充填（核心）
    # ------------------------------------------------------------------

    def populate_directory(
        self, parent_inode: int, cloud_items: Iterable[Dict]
    ) -> List[InodeEntry]:
        """一次性充填整份列举结果，并立刻对账（创建/改名后的路径与测试用）。

        readdir 的增量路径请用 :meth:`populate_listing_page` +
        :meth:`finalize_directory_listing`：拉一页填一页，只有游标走到结尾才做
        对账清理，避免把「这一页还没拉到的条目」当成云端已删除。
        """
        with self._lock:
            seen_names: Set[str] = set()
            seen_inodes: Set[int] = set()
            for name, candidates in self._group_items(cloud_items).items():
                self._register_child(
                    parent_inode, name, candidates, seen_names, seen_inodes
                )
            return self.finalize_directory_listing(parent_inode, seen_inodes)

    def populate_listing_page(
        self,
        parent_inode: int,
        cloud_items: Iterable[Dict],
        seen_names: Set[str],
        seen_inodes: Set[int],
    ) -> None:
        """增量充填一页云端列举结果：只登记，不对账，也不标记目录已加载。

        ``seen_names`` / ``seen_inodes`` 由同一次列举的所有页共享：

        - 同名只认第一次出现。云端按 ``updateTime`` 倒序返回，第一条就是最新
          的一份，和一次性列举时「取 updatedAt 最新」的选择一致；一次性列举
          里「优先保留本地已映射 fileId」的规则仍由 :meth:`_register_child` 处理。
        - ``seen_inodes`` 留给 :meth:`finalize_directory_listing` 做对账。
        """
        with self._lock:
            for name, candidates in self._group_items(cloud_items).items():
                if name in seen_names:
                    logger.debug(
                        "目录 inode=%s 后续页出现同名项 %r，保留先出现的一条",
                        parent_inode, name,
                    )
                    continue
                self._register_child(
                    parent_inode, name, candidates, seen_names, seen_inodes
                )

    def finalize_directory_listing(
        self, parent_inode: int, seen_inodes: Set[int]
    ) -> List[InodeEntry]:
        """列举游标走到结尾：清理陈旧子节点，并把目录标记为已完整加载。"""
        with self._lock:
            parent_entry = self.mapper.get_by_inode(parent_inode)
            if parent_entry is None or not parent_entry.is_dir:
                self._loaded_dir_inodes.discard(parent_inode)
                return []

            # 对账：清理本次云端列举已不存在的陈旧子节点。
            # 尚未上传的占位节点、以及仍在索引宽限期内的新建对象必须保留。
            for stale_inode in self.mapper.get_children_inodes(parent_inode):
                if stale_inode in seen_inodes:
                    continue
                stale_entry = self.mapper.get_by_inode(stale_inode)
                if stale_entry is not None and stale_entry.file_id.startswith(
                    PENDING_FILE_ID_PREFIX
                ):
                    continue
                if self.is_recent(stale_inode):
                    logger.debug(
                        "目录 inode=%s 新对象 inode=%s 仍在索引宽限期，暂不清理",
                        parent_inode, stale_inode,
                    )
                    continue
                logger.debug(
                    "目录 inode=%s 清理陈旧子节点 inode=%s", parent_inode, stale_inode
                )
                self.mapper.remove_by_inode(stale_inode)

            self._loaded_dir_inodes.add(parent_inode)
            return self.get_children(parent_inode)

    @staticmethod
    def _group_items(cloud_items: Iterable[Dict]) -> Dict[str, list]:
        """按名字归组，过滤空名、``.``/``..`` 与历史内部目录。"""
        grouped: Dict[str, list] = {}
        for item in cloud_items:
            name = str(item.get("name", "") or "").strip()
            if not name or name in (".", ".."):
                continue
            if name in HIDDEN_DIR_NAMES:
                logger.debug("跳过内部系统目录: %s", name)
                continue
            grouped.setdefault(name, []).append(item)
        return grouped

    def _register_child(
        self,
        parent_inode: int,
        name: str,
        candidates: list,
        seen_names: Set[str],
        seen_inodes: Set[int],
    ) -> Optional[InodeEntry]:
        """把「同一目录下的同名候选」注册成一个节点。

        - 同一目录内**按名字去重**：云端允许同名，而 POSIX 目录不允许，
          重复名字是 ls 出现重复行的直接原因；此处只保留一个并记录告警。
        - 若本地已有一个「刚新建/刚覆盖」的同名节点，说明云端搜索索引可能还没
          更新，此时直接保留本地版本，避免被滞后（甚至仍是旧内容）的云端结果
          覆盖或误删。
        """
        parent_entry = self.mapper.get_by_inode(parent_inode)
        if parent_entry is None or not parent_entry.is_dir:
            logger.error("无法充填非目录节点: inode=%s", parent_inode)
            return None

        child_path = self.child_path(parent_entry.path, name)
        existing = self.mapper.get_by_path(child_path)
        candidate_ids = {
            str(c.get("id") or c.get("file_id") or c.get("fileId") or "")
            for c in candidates
        }
        if existing is not None and str(existing.file_id).startswith(PENDING_FILE_ID_PREFIX):
            # 尚未上传成功的占位节点，云端不可能有，直接保留
            logger.debug(
                "目录 inode=%s 保留未上传的占位节点 %r (inode=%s)",
                parent_inode, name, existing.inode,
            )
            seen_names.add(name)
            seen_inodes.add(existing.inode)
            return existing
        if existing is not None and self.is_recent(existing.inode):
            if existing.file_id not in candidate_ids:
                # 云端索引还没收录这个新对象，保留本地版本以免被误删
                logger.debug(
                    "目录 inode=%s 保留索引宽限期内的节点 %r (inode=%s)",
                    parent_inode, name, existing.inode,
                )
                seen_names.add(name)
                seen_inodes.add(existing.inode)
                return existing
            # 索引已追上，撤销宽限期并走正常流程
            self.clear_recent(existing.inode)

        # 选谁：优先保留本地已映射的 fileId（覆盖写后云端会短暂出现新旧两份同名），
        # 其次取更新时间最新的一份，最后退化为第一个。
        chosen = candidates[0]
        if len(candidates) > 1:
            chosen = None
            if existing is not None:
                for candidate in candidates:
                    candidate_id = str(
                        candidate.get("id") or candidate.get("file_id")
                        or candidate.get("fileId") or ""
                    )
                    if candidate_id == existing.file_id:
                        chosen = candidate
                        break
            if chosen is None:
                chosen = max(
                    candidates,
                    key=lambda c: str(c.get("updateTime") or c.get("updated_at") or ""),
                )
            logger.warning(
                "目录 inode=%s 下出现 %s 个同名项 %r，保留 %s",
                parent_inode, len(candidates), name,
                chosen.get("id") or chosen.get("file_id"),
            )

        file_id = str(chosen.get("id") or chosen.get("file_id") or chosen.get("fileId") or "")
        if not file_id:
            logger.warning("跳过缺少 fileId 的云端条目: name=%r", name)
            return None
        is_dir = bool(chosen.get("isDir") or chosen.get("is_dir"))
        size = int(chosen.get("size") or 0)
        updated_at = str(chosen.get("updateTime") or chosen.get("updated_at") or "")

        entry = self.mapper.allocate_or_update(
            file_id=file_id,
            path=child_path,
            is_dir=is_dir,
            parent_inode=parent_inode,
            size=size,
            updated_at=updated_at,
        )
        # 云端已经能列出它了，撤销索引宽限期
        self.clear_recent(entry.inode)
        seen_names.add(name)
        seen_inodes.add(entry.inode)
        return entry

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def is_directory_loaded(self, inode: int) -> bool:
        """检查指定目录的子节点是否已经被拉取并充填"""
        return inode in self._loaded_dir_inodes

    def mark_directory_stale(self, inode: int):
        """标记目录过期（如新建文件/删除文件后需要重新刷新时）"""
        self._loaded_dir_inodes.discard(inode)

    def get_children(self, parent_inode: int) -> List[InodeEntry]:
        """获取指定父节点下已存在的所有子节点，按 inode 升序返回。"""
        children = []
        for child_inode in self.mapper.get_children_inodes(parent_inode):
            child_entry = self.mapper.get_by_inode(child_inode)
            if child_entry is not None:
                children.append(child_entry)
        return children
