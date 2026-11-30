# 架构详解

> 适用版本：v0.4.0（`yun.139.com` Web API 后端）。
> 旧 Skill / 沙箱 / 墓碑实现已整体归档在 [`.old-version/`](../.old-version/README.md)，
> 不参与打包、测试与运行。

本文说明当前实现的模块划分、数据流、并发模型，以及几个关键取舍：
**懒加载、写回、SQLite 日志、关机抢救**。

## 组件总览

```text
┌──────────────────────────── CLI ────────────────────────────┐
│ main.py   mount / unmount / status / setup / doctor / journal│
│ userconfig.py  tokens.py  service.py  sdnotify.py            │
└─────────────────────────────┬───────────────────────────────┘
                              ▼
                    ┌───────────────────┐
                    │ fuse/fuse_ops.py  │  pyfuse3 回调
                    │ MCloudFuseOps     │  阻塞操作进 trio 线程
                    └───┬───────────┬───┘
                        ▼           ▼
              ┌──────────────┐  ┌────────────────────┐
              │ mapping/     │  │ cache/             │
              │ id_map       │  │ meta_cache (LRU)   │
              │ tree         │  │ data_cache         │
              └──────┬───────┘  └─────────┬──────────┘
                     └──────────┬─────────┘
                                ▼
                    ┌──────────────────────┐     ┌───────────────────┐
                    │ client/wrapper.py    │────▶│ router/           │
                    │ DirectClientWrapper  │     │ rate_limiter/retry│
                    └──────────┬───────────┘     └───────────────────┘
                               ▼
                    ┌──────────────────────┐
                    │ client/web139.py     │  签名 / 鉴权 / 端点
                    └──────────┬───────────┘
                               ▼
                         yun.139.com Web API
```

旁路组件：

| 模块 | 职责 |
| --- | --- |
| `journal.py` | SQLite 写回日志；元数据持久化，payload 留在 tmpfs |
| `fsutil.py` | 判断目录在 tmpfs 还是持久盘 |
| `lock.py` | 同一缓存目录的 `flock` 互斥 |
| `setup.py` + `tui.py` | 首次设置向导（curses）与行模式 |
| `webui.py` | 一次性设置页：仅 setup 期间存活，token 链接 60 秒一次性有效 |
| `service.py` | `systemd --user` 单元生成、安装、状态 |
| `sdnotify.py` | `READY` / `STATUS` / `EXTEND_TIMEOUT_USEC` |

## 启动与生命周期

```text
mcloud-fuse
  ├─ 读 config.json + 环境变量
  ├─ token 缺失/过期 → setup TUI
  ├─ CacheLock(cache_dir).acquire()          # 同一目录只允许一个挂载
  ├─ DirectClientWrapper()                    # 加载 token、准备 HTTP
  ├─ pyfuse3.init(mountpoint)
  ├─ sdnotify.ready()                         # systemd Type=notify 就绪
  ├─ 后台线程 recover_pending_uploads()
  └─ trio + pyfuse3.main()
        │
        └─ SIGTERM / SIGINT
             ├─ sdnotify.extend_timeout()     # 有界，最多 30s
             ├─ rescue_pending_uploads()      # tmpfs → state/rescue
             ├─ flush_deletes()               # 删除队列收尾
             └─ pyfuse3.close()
```

- `mcloud-fuse mount` 也走同一条路径；unit 的 `ExecStart` 就是它。
- 手动运行没有 `NOTIFY_SOCKET` 时，`sdnotify` 全部 no-op。
- systemd 单元的 `Type=notify` 保证 `systemctl start` 在挂载点真正可用后才返回。

## 进程与并发

- FUSE 事件循环跑在 **trio** 上；所有回调是 `async`。
- 阻塞操作（HTTP、磁盘、sha256）通过 `trio.to_thread.run_sync` 进入工作线程。
- 共享状态用 `threading.RLock` 保护：`InodeMapper`、`MetaCache`、`DataCache`、
  `DirectoryTree`、SQLite 日志。
- **读句柄持有真实 fd**：`open` 后把 fd 记在 `_read_fds[fh]`，`read` 用 `os.pread`，
  不会互相改文件偏移。
- **缓存条目钉住**：读句柄存续期间禁止 LRU 删除；淘汰只摘映射，最后一个句柄
  `release` 后才真正 `unlink`（POSIX 语义）。
- **缓存目录锁**：`flock` 锁住 `cache_dir/.mcloud-fuse.lock`，进程被 kill 时内核自动释放。

## inode / 路径 / fileId

`InodeMapper` 维护三张表：

| 表 | 方向 | 用途 |
| --- | --- | --- |
| `_inode_to_entry` | inode → `InodeEntry` | `getattr` / 内核回调 |
| `_path_to_inode` | 本地绝对路径 → inode | `lookup` / 路径解析 |
| `_file_id_to_inode` | 云盘 fileId → inode | 上传后重映射、去重 |

- inode 从 2 单调递增（1 是根），**永不复用**；`readdir` 的 `next_id` 依赖这一点。
- 新建文件先分配 `pending-<uuid>` 占位 fileId，上传成功后 `remap_file_id` 换成真实
  fileId，**inode 不变**，已打开句柄不受影响。
- 同名覆盖时，旧 inode 被回收，路径归属唯一。

## 目录充填

`DirectoryTree` 是目录视图唯一入口，有两条路径：

**一次性充填**（`populate_directory`，创建/改名后的对账、测试与老调用方）：

1. 过滤历史内部目录（`.TrashBin` / `.MCloudHydrate`）；
2. 同名去重：云端允许同名，POSIX 不允许；优先保留本地已映射的 fileId，否则取
   `updatedAt` 最新的一条；
3. 索引宽限期：本地刚创建的节点在云端索引里可能还查不到，默认保留 300 秒；
4. 对账清理：本轮云端没返回且不在宽限期的旧子节点会被移除。

**分片充填**（`readdir` 的默认路径）：

```text
opendir(inode) ──► FUSE readdir(start_id=0)
                     ├─ 已有子节点（inode 升序）> start_id → 回给内核
                     └─ 没有可回的 → 拉一页 /file/list（首屏 100 条，后续 500 条）
                          └─ populate_listing_page（只登记，不对账）
                               └─ 内核带新 next_id 再来，直到游标结束
                                    └─ finalize_directory_listing（对账 + 标记已加载）
```

- 一次 `readdir` 最多拉一页、最多回 `READDIR_REPLY_LIMIT` 条，所以首屏延迟
  是一页的时间，而不是整个目录（1.2 万项原本要 50 秒）；
- `next_id` 仍然用 inode：inode 全局单调递增，新条目的 inode 一定比已回的大，
  中途新增不会造成重复或跳过（见 [readdir 事故复盘](postmortem-readdir.md)）；
- **对账只在游标结束时做**：还没拉到的页不能当成「云端已删除」，否则分页会把
  后面的子节点误删；一次列举的 `seen_names` / `seen_inodes` 由所有页共享；
- `lookup` / `unlink` / `rename` 需要「名字全集」，走 `_load_directory`：共享
  同一个分页状态把剩余页拉完，不会把 `readdir` 已经拉过的页再拉一遍；
- 半途失败（网络/鉴权）会丢弃分页状态并返回 errno；下次列举从第一页重来，
  不会留下一个错位的游标；
- 状态按目录保留，最多 `READDIR_MAX_ACTIVE_LISTINGS` 份（默认 64，LRU 淘汰）；
  被淘汰只是丢掉进度，不影响正确性。

`MetaCache` 对 `getattr` 做 TTL 缓存（默认 60 秒），并用 LRU 限制条数
（默认 4096），避免浏览超大目录时内存无限增长；`readdir` 的目录视图由
`DirectoryTree` 的「已加载」标记 + 分页状态维护，不再走 60 秒快照缓存。

## 懒加载读路径

默认 **所有文件** 懒加载（`MCLOUD_LAZY_READ=1`）：

```text
open(inode, O_RDONLY)
  └─ open_lazy(fileId, name, size)
       └─ 建一个大小已知的稀疏文件，不下载内容；句柄钉住该条目

read(fh, off, size)
  └─ ensure_range(fileId, off, size)
       ├─ 命中已覆盖分片 → 直接 pread
       ├─ 缺块 → download_range(4MiB 对齐)
       └─ 服务端不支持 Range（HTTP 200）
            → 整文件落盘并升级为完整缓存
```

- 稀疏文件按 `st_blocks` / 已覆盖分片计费，100GB 空壳不会算成 100GB 缓存；
- 需要完整内容的地方（覆盖写、`truncate`、`rename` 上传）必须走
  `ensure_complete()`，绝不把部分文件当完整文件上传；
- `MCLOUD_LAZY_READ=0` 或 `MCLOUD_EAGER_DOWNLOAD_LIMIT>0` 可退回整文件下载策略；
- 不预取、不全盘同步、启动时不列举整棵树。

## 写回路径

```text
create()/open(O_WRONLY)
  └─ create_write_buffer(key)     新建 .wb（O_TRUNC），日志状态 building
     key = inode-N-<随机后缀>     每个写句柄一条，互不覆盖

write(fh, off, data)
  └─ 直接写 .wb；检查写回上限 + 剩余空间（ENOSPC）

flush(fh) / fsync(fh)
  └─ mark ready → uploading → 上传 → 清日志，保留 .wb
       └─ flush 在 close(2) 时调用：它的错误会回给应用（release 的错误会被内核丢弃）

release(fh)
  └─ 需要时再上传 → remap fileId → finalize
       └─ .wb 改名进读缓存（同文件系统零拷贝；跨文件系统回退拷贝）
```

要点：

- 写回日志状态：`building → pending → uploading → uploaded/清除`；
- **每个写句柄一条 key**：同一 inode 可以被并发打开写，各自一份 `.wb` 与日志，
  谁也不会覆盖谁；inode 号跨会话复用也不会撞上上一轮的残留；
- 新建暂存用 `O_TRUNC`，绝不在旧 payload 的尾部续写；
- 崩溃在 `building` 阶段不会上传半成品；
- 上传成功后再清日志；`uploading` 崩溃由下次启动**证明式核对**（见下）；
- `flush` 之后若继续写，会立刻用新基线重新登记 `building`，崩溃时按半成品
  标 `lost`，不会被误当成已上传；
- 云盘要求先给总大小，所以必须整文件落本地后上传，**不支持随机写**；
- 分片大小默认 100MiB，严格按序上传；失败重试，末片后 `file/complete`；
- 覆盖写冲突：提交前比对 `updatedAt`，默认另存 `name.conflict-<host>-<ts>`，
  `MCLOUD_CONFLICT=error` 则返回 `ESTALE`。

## 删除 / 回收站

`unlink` / `rmdir`：

```text
默认：/file/batchDelete → 轮询 /task/get 到 Succeed
trash：/recyclebin/batchTrash → 可在 mcloud-fuse trash 恢复
```

- 删除是**真删除**，不是墓碑；
- `batchDelete` / `batchMove` 返回 `taskId`，客户端等任务结束才返回，避免 `rm` 后
  对象又出现在下一次 `ls`；
- 但 FUSE 层是**批量优先**：`unlink` 只把 fileId 放进隐藏集与后台队列，
  `rm -rf` 不会逐个等网络（`DELETE_BATCH_MAX=100`）；
- 后台失败按 0.5s / 1s 退避重试，最多 3 次；`404` 视为成功（对象已经不在了），
  `403` / 鉴权失败不重试；
- 最终失败时**对象从隐藏集移除**——它会重新出现在 `ls` 里（云端确实没删掉），
  同时写一条 `~/.local/state/mcloud-fuse/delete-failures.json`，
  `mcloud-fuse status` / `doctor` 会显示；再次 `rm` 成功会清掉该记录；
- 网页端删除的对象也出现在回收站 CLI 里。

## SQLite 写回日志与恢复

日志数据库：`~/.local/state/mcloud-fuse/writeback-<hash>.sqlite3`（0600，按写回目录分库）。

| 字段 | 说明 |
| --- | --- |
| `key` | 本地写回 key（`inode-N-<随机后缀>`，每个写句柄一条） |
| `target_dir_id` / `file_name` | 目标目录与文件名 |
| `payload_path` | `.wb` 或 rescue 文件路径 |
| `base_file_id` / `base_updated_at` | 覆盖写冲突基线 |
| `state` | `building` / `pending` / `uploading` / `rescued` / `lost` |
| `size` / `last_error` | 诊断信息 |

启动时后台补传：

1. `uploading`：**只有能证明上传落地**才清日志——覆盖写要求远端仍是同一个
   fileId 且 `updatedAt` 已变化、晚于 payload 落盘；新建文件要求远端对象的
   `updatedAt` 不早于 payload 的 mtime（5 秒容差）。时间戳缺失/对不上一律
   退回 `pending` 重传：宁可多一个冲突副本，也不能把没上传的写回当成功删掉；
2. `building`：半成品，标记 `lost`，不上传；
3. `pending` / `rescued`：从 payload 路径补传；成功转读缓存并清日志；
4. payload 不存在：标记 `lost`，保留记录供 `journal list` 查看。

补传在挂载后后台执行，不阻塞 FUSE 就绪。

## 关机抢救

收到 `SIGTERM` / `SIGINT`：

1. 通过 `sd_notify` 申请一次有界停止延时（默认最多 30 秒）；
2. 只挑 `pending` / `uploading`，按大小从小到大复制到
   `~/.local/state/mcloud-fuse/rescue/<hash>/`；**仍被写句柄占用的 key 跳过**
   （搬走会让后续 `write` 撞 `ENOENT`，也会把截断内容当完整文件上传）；
3. `.part` + `fsync` + 原子 `rename`，更新日志 `payload_path`，状态 `rescued`；
4. 超时/超单文件/超总量/空间不足就跳过，记录原因；`building` 不搬；
5. 下次启动从持久盘补传。

`TimeoutStopSec=60`，抢救自身默认 20 秒硬超时；断电 / SIGKILL 仍无法抢救，
只能靠把 `MCLOUD_WRITE_BACK_DIR` 指到持久盘。

## 资源上限

| 资源 | 默认 | 机制 |
| --- | --- | --- |
| 读缓存 | `min(512, 10% RAM)`，至少 128MiB | LRU，按实际占用 / 已读分片计费 |
| 写回 | `min(1024, 10% RAM)`，至少 256MiB | 写前检查，超限 `ENOSPC` |
| 剩余空间 | 64MiB 保底 | `disk_usage` |
| 元数据 | 4096 条 | `MetaCache` LRU |
| 关机遇失抢救 | 1GiB / 单文件 512MiB / 20 秒 | 有界复制 |

## 限流、重试与错误映射

- `RateLimiter`：并发 3 + 5 RPS（可环境变量覆盖）。
- `requests` 连接层：`Retry(connect=2, read=0, status=0)`，只重试「连接没建起来」，
  已发出的 POST 不会被重发。
- `retry_call`：指数退避 + 抖动，接入**幂等读**——目录列举、配额、`get_file` /
  `batch_get`、下载地址、任务轮询；5xx / 408 / 429 最多 3 次，4xx 与鉴权失败
  立即返回。创建 / 上传 / 删除 / 移动不自动重试（重发可能重复建对象）。
- `MCloudFuseOps._to_fuse_error` 优先用 `MCloudAPIException.errno_hint`
  （由 HTTP 状态 / 业务码算出），没有结构化信息才退回消息匹配：

| HTTP / 情况 | errno |
| --- | --- |
| 401 / 403 / token 过期 | `EACCES` |
| 404 / 410 | `ENOENT` |
| 409 | `EEXIST` |
| 412 | `ESTALE` |
| 413 | `EFBIG` |
| 423 / 503 | `EBUSY` |
| 425 / 429 | `EAGAIN` |
| 507 / 本地盘满 | `ENOSPC` |
| 5xx / 未知 | `EIO` |

## 历史实现

v0.3.0 的 Skill 通道、沙箱、`.MCloudHydrate`、墓碑删除与 `.TrashBin` 复制逻辑
全部在 [`.old-version/`](../.old-version/README.md)，仅作对照，不参与构建与测试。
