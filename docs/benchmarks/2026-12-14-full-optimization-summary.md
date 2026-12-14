# Codeersite 全链路性能优化全景报告

> **覆盖周期**：2026-12-09 ～ 2026-12-14 · **关联提交**：`a0d590a` → `1a4103d` → `21e7249`（`main`）
> **目标架构**：Flask 3 + SQLAlchemy 2 + Gunicorn (`gthread`) + PostgreSQL 16 + ParadeDB (`pg_search 0.28.0`)

---

## 1. 总体成果一览

通过四个渐进式压测—诊断—改造—验证闭环，Codeersite 完成了从**本地开发机 59 RPS、N+1 SQL 泛滥、10x 数据下搜索雪崩与并发死锁、生产 320m OOM**，到**单机 1,221+ RPS 混合吞吐（纯读 1,292 RPS）、数据库 7,239 TPS 同步持久化写入、零临时盘溢出、零死锁、数据库彻底退出瓶颈**的完整演进。

```mermaid
flowchart LR
    S0["起点基准 (1x 本地)<br/>峰值 59 RPS · 64 SQL/req"]
    S1["阶段一: ORM与索引<br/>(a0d590a)<br/>220 RPS (3.72x) · SQL降85%"]
    S2["阶段二: 10x远程诊断<br/>(archlinux 64GB)<br/>暴露搜索雪崩与看板死锁"]
    S3["阶段三: BM25与并发根治<br/>(1a4103d)<br/>1,221 RPS (3.79x) · 0死锁"]
    S4["阶段四: PG内核调优<br/>(21e7249)<br/>7,239 TPS写 · 消OOM与阻塞"]
    S5["当前状态<br/>WSGI CPU-bound<br/>可水平扩展"]

    S0 --> S1 --> S2 --> S3 --> S4 --> S5
```

| 维度 | 优化前起点 | 优化后终态 | 提升幅度 | 对应提交 |
|---|---|---|---|---|
| 典型读端点单请求 SQL 数 | `projects_list` 62 / `kanban` 64 / `questions` 22 | `projects_list` 5 / `kanban` 9 / `questions` 4 | **减少 82%~92%** | `a0d590a` |
| 本地 1x 基准吞吐（`1w×4t`） | 59.23 RPS（`C=1` P50 49.5 ms） | 220.35 RPS（`C=1` P50 10.6 ms） | **3.72× 吞吐 / 4.68× 延迟** | `a0d590a` |
| 10x 混合峰值吞吐（`16w×4t`） | 322.32 RPS（27 次死锁） | **1,221.18 RPS（0 死锁）** | **3.79×** | `1a4103d` |
| 10x 纯读峰值吞吐（`8w×4t`） | 304.02 RPS（`C=1` P99 505.5 ms） | **1,292.19 RPS（`C=1` P99 11.3 ms）** | **4.25× 吞吐 / 44.7× 尾延迟** | `1a4103d` |
| `GET /api/search` 延迟（10x） | `C=1` Avg 164.7 ms / DB 551.2 ms | **`C=1` Avg 3.61 ms / DB 3.63 ms** | **45.6× 端到端 / 152× DB** | `1a4103d` |
| 搜索临时盘溢出（每轮压测） | 10.41 ～ 11.69 GB | **0.00 GB** | **彻底归零** | `1a4103d` |
| 看板并发跨列移动死锁 | 27 次（混合）/ 63 次（无搜索消融） | **0 次**（含 12 线程并发单测护航） | **彻底根治** | `1a4103d` |
| 写端点单请求 SQL（首次成就） | `write_question` 45 / `write_vote` 45 | **21 / 23** | **减半** | `1a4103d` |
| PG 高写 WAL 风暴（`c=64, 40s`） | 6,300.7 TPS · P99 36.83 ms · 6 次强制 Checkpoint | **7,238.7 TPS · P99 14.57 ms · 0 次强制 Checkpoint** | **+14.9% 吞吐 / 2.53× P99** | `21e7249` |
| PG 后端同步驱逐脏页 `buffers_backend` | 649,541 次（40s 写入） | **0 次** | **彻底归零** | `21e7249` |
| PG 复杂大聚合与 26k 宽行排序 | 92.2 TPS · 临时盘溢出 3,119 MB | **121.0 TPS · 临时盘 0 MB（排序提速 3.38×）** | **+31.2% 吞吐** | `21e7249` |
| 生产容器内存稳定性 | `mem_limit: 320m` → 16 并发秒级 **OOMKilled(137)** | `mem_limit: 24g, shm_size: 10g` 稳定运行 | **消除 OOM 隐患** | `21e7249` |

---

## 2. 阶段一：本地对数压测与 ORM / 索引 / 连接池基础优化（`a0d590a`）

### 2.1 问题诊断
在本地开发机上搭建对数并发档位（`C ∈ [1, 2, 4, 8, 16, 32, 64, 128]`）压测，并引入 SQLAlchemy 事件探针统计单请求 SQL 次数，暴露出典型 ORM 性能黑洞：
- **严重 N+1 查询**：`projects_list` 单次请求触发 **62 条 SQL**（每条项目单独查成员数、Issue 数、作者），`kanban_columns` 触发 **64 条 SQL**，`questions_list` 触发 **22 条 SQL**。
- **二进制大字段过度加载**：`User.avatar_blob`（~40KB PNG）在所有列表序列化时随 `SELECT users.*` 被无差别读取与传输。
- **索引缺失与统计拆分**：高频排序（`is_pinned DESC, created_at DESC`）、多态评论/投票/收藏查询缺少复合索引；`/api/stats` 串行执行 4 条独立 `COUNT(*)`。
- **连接池未显式配置**：未通过环境变量管理 `pool_size` / `max_overflow` / `pool_pre_ping`。

### 2.2 改造措施（22 文件，+419 / -108）
- **批量预加载与聚合**：在 `project_service.py`、`question_service.py`、`issue_service.py`、`kanban_service.py` 引入 `selectinload` 与 `GROUP BY IN (...)` 批量计数，彻底消除 N+1。
- **延迟加载大字段**：对 `User.avatar_blob` 应用 `deferred` 列加载，仅头像下载接口按需读取。
- **复合索引迁移**：新增 Alembic 迁移 `c3d4e5f6a7b8_add_performance_indexes.py`，补齐问答、项目、Issue、评论、通知、搜索表高频索引；将 `/api/stats` 合并为单条标量子查询 SQL。
- **可配置连接池**：在 [`src/api/app/config.py`](../../src/api/app/config.py) 支持 `DB_POOL_SIZE`、`DB_MAX_OVERFLOW`、`pool_pre_ping=True`、`pool_recycle=1800`。

### 2.3 实测对比（本地 1x 数据集）

| 端点 | 优化前 SQL 数 | 优化后 SQL 数 | 降幅 |
|---|---:|---:|---:|
| `kanban_columns` | 64 | **9** | -85.9% |
| `projects_list` | 62 | **5** | -91.9% |
| `questions_list` | 22 | **4** | -81.8% |
| `issues_list` | 13 | **9** | -30.8% |
| `user_profile` | 8 | **3** | -62.5% |
| `stats` | 4 | **1** | -75.0% |

| 并发 `C` | Baseline RPS | Optimized (`1w×4t`) RPS | Baseline P50 / P99 | Optimized P50 / P99 |
|---:|---:|---:|---:|---:|
| 1 | 15.67 | **57.39** (3.66×) | 49.53 / 168.00 ms | **10.59 / 59.81 ms** |
| 4 | 53.23 | **196.37** (3.69×) | 66.90 / 207.58 ms | **13.85 / 74.73 ms** |
| 32 | 58.66 | **220.35** (3.76×) | 517.54 / 730.19 ms | **134.48 / 242.04 ms** |

> 本地开发机受限于虚拟化 Docker 与单机算力，在 `C≥64` 与多 Worker 下压测器与服务争抢资源，无法客观评估更大规模下的扩展性，因此进入阶段二：迁移至独立 Linux 物理机进行 10x 读写混合压测。

---

## 3. 阶段二：远程 64GB 主机 10x 放大压测与架构诊断

### 3.1 实验环境与方法
- **硬件**：`archlinux`（AMD Ryzen 9 7940H 8C/16T、62 GiB RAM、NVMe SSD）。
- **10x 基准数据集**（204 MB）：500 用户（300 含 40KB PNG 头像）、30 标签、5,000 问题、10,000 回答、1,000 项目、5,030 成员、2,000 里程碑、10,000 Issue、48 张看板卡、5,000 评论、5,000 通知、**26,000 条 `search_documents`**。
- **压测框架**：使用 Go 1.27 编写高并发原生压测器（`ulimit -n 65535`，32 压测用户 JWT 池），覆盖 `C ∈ [1, 2, 4, 8, 16, 32, 64, 128, 256, 512]` 与多 Worker 矩阵（`1w×4t` / `4w×4t` / `8w×4t` / `16w×2t` / `16w×4t`），每次实验前通过 `TEMPLATE codeersite_bench_tpl` 秒级重建干净库并采集 `pg_stat_statements` 与系统资源监控。

### 3.2 暴露的两大 P0 级架构瓶颈
1. **P0-1：搜索查询在 10x 规模下全面雪崩（占总 DB 耗时 97.7%）**
   - `pg_trgm` 基于 3-gram，**完全无法索引 2 字中文词**（如 `索引`、`性能`、`并发`），退化为全表 `Seq Scan`（~53 ms）。
   - 高频词（如 `python`，命中全部 26,000 行）叠加 `count(*) OVER()` 窗口函数时，触发 `WindowAgg` 物化 26,000 条宽行超出 `work_mem=16MB`，单轮压测向磁盘溢出 **10.41 ～ 11.69 GB 临时文件**，均值 **551.24 ms**，直接将 16 核机器的总吞吐死死压在 **~365 RPS**。
2. **P0-2：看板并发跨列移动死锁（AB-BA Deadlock）**
   - `KanbanService.move_card` 先批量 `UPDATE position - 1` 更新源列，再批量 `UPDATE position + 1` 更新目标列，无确定性加锁顺序。
   - 在 `16w×4t` 混合压测中直接触发 **27 次死锁 / 27 个 500 错误**；在移除搜索干扰的消融组（`A-nosearch`）中，暴露出 **63 次死锁**，导致 `C=64` 吞吐暴跌至 203 RPS、P99 飙升至 **6,907.8 ms**（最长锁等 14.7 秒）。

### 3.3 搜索架构决策（[ADR-0002](../adr/0002-paradedb-bm25-search.md)）
针对“是否回归最初的双库方案（MongoDB 搜索）”与“PG 内建 ParadeDB BM25”做了架构权衡：
- 自托管社区版 MongoDB 缺乏 Atlas Search（Lucene），内置 `$text` 不支持中文分词且引入跨库双写一致性与额外运维成本。
- **最终决策**：保持 **PostgreSQL 单一主存储**，升级镜像至 `paradedb/paradedb:0.28.0-pg16`，采用内建 Rust/Tantivy **BM25 倒排索引**（`pdb.chinese_compatible` 中文分词 + `source_type::pdb.literal` 下推 + Top-K Block-Max 剪枝 + 索引段统计计数），与业务数据保持**单事务 ACID 同步**，并保留标准 PG16 `tsvector + pg_trgm` 自动降级路径。

---

## 4. 阶段三：ParadeDB BM25 搜索、死锁根治与写路径减负（`1a4103d`）

### 4.1 关键工程改造（15 文件，+719 / -199）
1. **ParadeDB BM25 检索与优雅降级**：
   - [`search_document.py`](../../src/api/app/models/search_document.py) 与迁移 [`d4e5f6a7b8c9_add_paradedb_bm25_search_index.py`](../../src/api/migrations/versions/d4e5f6a7b8c9_add_paradedb_bm25_search_index.py)：新增合并列 `search_text`；检测 `pg_search` 可用时创建 `ix_search_documents_bm25`，标准 PG 环境自动跳过。
   - [`search_service.py`](../../src/api/app/services/search_service.py)：缓存 BM25 索引检测，走 `search_text &&& :q OR title &&& (:q::pdb.boost(3))` + `pdb.score(id) DESC` + `left(body_text, 200)` 裁剪；降级路径拆分分页与 `count()` 避免 `WindowAgg` 溢盘。
   - 同步更新 Dev/Prod Docker Compose、CI workflow 与 [`conftest.py`](../../src/api/tests/conftest.py)。
2. **看板并发死锁根治**：
   - [`kanban_service.py`](../../src/api/app/services/kanban_service.py)：所有写操作统一获取项目级事务咨询锁 `pg_advisory_xact_lock(md5('kanban:' || project_id)[:15])`；`move_card` 持锁后 `refresh` 防止陈旧列 ID，在内存重排后仅更新变更位置并单次提交。
   - [`test_concurrency.py`](../../src/api/tests/test_concurrency.py)：新增 12 线程 × 48 次反向跨列移动并发回归测试，断言 0 异常且位置连续。
3. **写路径 SQL 减负（P1）**：
   - [`tag_service.py`](../../src/api/app/services/tag_service.py) & [`question_service.py`](../../src/api/app/services/question_service.py)：标签计数更新按 `tag_id` 升序排列防 AB-BA 锁冲突，改用增量原子更新。
   - [`badge_service.py`](../../src/api/app/services/badge_service.py)：复用单条 `get_user_stats()` SQL，仅查 `Badge.slug`，按需加用户级咨询锁并批量写入 `UserBadge` + `Notification`（`write_question` 首次成就 `45 → 21 SQL`，`write_vote_new` `45 → 23 SQL`）。

### 4.2 10x A/B 对比结果（详见 [2026-12-14-10x-ab-benchmark.md](./2026-12-14-10x-ab-benchmark.md)）

| 配置 (`w×t`) | 模式 | A 组峰值 RPS | **B 组峰值 RPS** | 倍率 | `C=1` P99 (A → B) | 死锁/错误 (A → B) | 临时盘溢出 (A → B) |
|---|---|---:|---:|---:|---:|---:|---:|
| `1w × 4t` | 混合 | 127.88 | **307.54** | **2.40×** | 473.3 → **16.3 ms** | 0 → **0** | 4.35 GB → **0 GB** |
| `4w × 4t` | 混合 | 318.19 | **874.88** | **2.75×** | 474.5 → **16.3 ms** | 0 → **0** | 10.11 GB → **0 GB** |
| `8w × 4t` | 混合 | 365.06 | **1,157.42** | **3.17×** | 477.8 → **21.2 ms** | 0 → **0** | 10.41 GB → **0 GB** |
| `16w × 4t` | 混合 | 322.32 | **1,221.18** | **3.79×** | 495.3 → **18.7 ms** | **27** → **0** | 10.82 GB → **0 GB** |
| `8w × 4t` | 纯读 | 304.02 | **1,292.19** | **4.25×** | 505.5 → **11.3 ms** | 0 → **0** | 11.69 GB → **0 GB** |

- **全量回归测试**：ParadeDB 环境 **192 passed**，标准 PG16 降级路径 **39 passed**，0 失败。
- **瓶颈转移**：`16w×4t` 下 Gunicorn 吃满 **1,084% CPU**（RSS 1,752 MB），数据库正式退出性能瓶颈。

---

## 5. 阶段四：PostgreSQL 16 + ParadeDB 内核参数实测、消融与配置落地（`21e7249`）

### 5.1 为什么必须系统调优 PostgreSQL？
阶段三结束后，两个工程问题浮现：
1. 现行 [`docker/docker-compose.prod.yml`](../../docker/docker-compose.prod.yml) 仍沿用早期 2GB 小主机的 `mem_limit: 320m` + 默认 `shm_size=64m`，且未配置任何 PG 参数。而 ParadeDB 默认 `shared_buffers=128MB` + `paradedb.mutable_segment_cache_size=64MB`（共享内存基线 ~192MB），存在极高 OOM 风险。
2. 生产主机具备 **64GB RAM + 多核 + NVMe SSD**，需要通过科学实测与单变量消融（而非照搬经验模板）确定最优内核参数。

### 5.2 实证一：原生产 `320m` OOM 复现（`P3_prod320m`）
严格复现 `--memory=320m --memory-swap=320m` 与出厂默认 PG 参数，在仅 16 并发混合负载下数秒即被 Linux 内核杀死：
```text
FINAL: Running=false OOMKilled=true ExitCode=137
```

### 5.3 实证二：高写 WAL 风暴与单变量消融（`write_wal`，`c=64, 40s`，严格 `fsync=on, synchronous_commit=on`）

| Profile | 关键差异 | TPS | P50 / P99 (ms) | WAL/kTX (MB) | FPI 次数 | 强制 Checkpoint | Checkpoint 写耗时 | `buffers_backend` | Autovacuum |
|---|---|---:|---|---:|---:|---:|---:|---:|---:|
| **`P0_default`** | PG16 出厂默认（`sb=128MB, max_wal=1GB`） | 6,300.7 | 8.96 / **36.83** | 11.77 | 133,118 | **6 次** | **30,344 ms** | **649,541** | 0 |
| **`P1_v2_2g`** | 上轮粗调（`sb=2GB, max_wal=1GB`） | 6,760.2 | 9.01 / 18.95 | 12.22 | 165,577 | **6 次** | **27,827 ms** | **87,332** | 0 |
| `P2_64g_tuned` | 深度调优（`sb=16GB, max_wal=8GB, lz4, jit=off`） | 6,974.8 | 8.42 / 22.68 | **10.18** | **85,263** | **0 次** | **0 ms** | **0** | 6 |
| **`P2d_sb8g`（胜出）** | 同 P2，**`shared_buffers=8GB`, `eff_cache=40GB`** | **7,238.7** | **8.36 / 14.57** | **10.29** | 92,695 | **0 次** | **0 ms** | **0** | 6 |
| `P2c_wal_nocomp` | 同 P2，`wal_compression=off` | 7,185.4 | 8.52 / 15.22 | 10.62 | 89,258 | 0 次 | 0 ms | 0 | 6 |
| `P2b_commit_delay` | 同 P2，`commit_delay=500, siblings=5` | 6,804.2 | 9.05 / 13.98 | 10.43 | 91,826 | 0 次 | 0 ms | 0 | 6 |
| *`P2e_async_ref`* | *理论上限参照：`synchronous_commit=off`* | *9,789.0* | *5.39 / 21.39* | *9.98* | *110,282* | *0 次* | *0 ms* | *0* | *6* |

### 5.4 实证三：复杂聚合与 26k 宽行排序（`heavy_query`，`c=16, 15s`）
- `P0_default`（`work_mem=4MB`）：92.2 TPS，15 秒产生 **406 个临时文件 / 3,118.8 MB 溢盘**、`buffers_backend=6,408`，26k 宽行排序 SQL 均值 **66.21 ms**。
- `P2d_sb8g`（`work_mem=32MB, jit=off`）：**121.0 TPS（+31.2%）**，临时盘溢出与 `buffers_backend` **均为 0**，宽行排序 SQL 均值 **19.58 ms（提速 3.38×）**。

### 5.5 打破教条的 5 条消融结论
1. **最大收益来自消除强制 Checkpoint 与后端刷脏页**：`max_wal_size=8GB` + `checkpoint_timeout=15min` + `wal_buffers=64MB` + 积极 `bgwriter`，将 30.3 秒 Checkpoint 阻塞与 64.9 万次 `buffers_backend` 全部归零，高写 P99 降低 **2.53×**。
2. **`shared_buffers=8GB` 优于 `16GB`**：在 64GB 混合部署宿主机上，减小 buffer descriptors 开销并把更多内存让给 Linux Page Cache 与 ParadeDB Tantivy mmap 索引，吞吐反而更高（7,238.7 vs 6,974.8 TPS）、P99 更稳（14.57 vs 22.68 ms）。
3. **`commit_delay=500` 在 NVMe SSD 上负收益**：NVMe `fdatasync` 仅需数百微秒，强制等待反而降吞吐（7,238 → 6,804）且拉高 P50，保持 `commit_delay = 0`。
4. **`autovacuum` 调优防止热点表膨胀与索引退化**：`naptime=15s`、`vacuum_scale_factor=0.05`、`cost_limit=1000` 在 30s 热点写入下自动将 `tags` 死元组从 **4,212 压至 0**，同时维持 ParadeDB `visibility_map` 新鲜。
5. **严守 ACID 底线**：`synchronous_commit=on`、`fsync=on`、`full_page_writes=on` 全局保持开启；`wal_compression=lz4` 以极低 CPU 成本降低写放大。

### 5.6 最终落地配置
- 生产配置：[`postgresql.prod.conf`](../../docker/postgres/postgresql.prod.conf) + [`docker-compose.prod.yml`](../../docker/docker-compose.prod.yml)（`postgres`: `mem_limit: 24g, shm_size: 10g, max_connections=400`；`api`: `mem_limit: 4g`, `${API_WORKERS:-8}×${API_THREADS:-4}`, 连接池 `10+20`，总峰值连接 `280 < 400`）。
- 开发配置：[`postgresql.dev.conf`](../../docker/postgres/postgresql.dev.conf) + [`docker-compose.dev.yml`](../../docker/docker-compose.dev.yml)（轻量 `shared_buffers=256MB`, `shm_size: 512m`，对齐规划器与慢查询日志）。
- 专项报告：[2026-12-14-postgres-tuning-benchmark.md](./2026-12-14-postgres-tuning-benchmark.md) · 项目文档：[CLAUDE.md](../../CLAUDE.md)。

---

## 6. 当前系统瓶颈定位与后续演进建议

目前系统已处于健康、可预期的 **Python WSGI 应用层 CPU-bound** 状态，数据库具备数倍余量（直连写入 >7,200 TPS，API 全栈混合 ~1,220 RPS）。后续如需继续向 50x/100x 数据量或更高并发演进，推荐优先级如下：

| 优先级 | 优化项 | 现状与依据 | 预期收益 |
|---|---|---|---|
| **P1（稳定性）** | 修复 `write_vote` 极低频死锁 | 压测 `16w×4t` 在 `C=128/256` 偶发 1/60,000 次 `UPDATE questions SET vote_count=...` 死锁 | 消除高并发极端同目标投票 500 |
| **P2（读热路径）** | `/api/stats` 短 TTL 缓存（如 15s）与 `questions_list` 总数近似/缓存 | 当前 DB Top 读开销为 `SELECT count(*) FROM questions`（3.23 ms）与 `/api/stats`（4.76 ms） | 50x/100x 规模下保持列表与首页亚毫秒级 DB 开销 |
| **P2（写入减负）** | 评估清理 `search_documents` 冗余旧 GIN 索引 | 启用 ParadeDB BM25 后，`search_documents` 仍同步维护 3 个旧 GIN 索引（占 49 MB 索引体积的一大半） | 进一步降低写入 WAL 与 CPU 开销（需确认生产不再回退标准 PG） |
| **P3（容量验证）** | 50x / 100x 数据规模压测（130K~260K 搜索文档） | `archlinux:~/bench-codeersite/` 工具链已就绪 | 验证 `shared_buffers=8GB` 与 ParadeDB 在百万级文档下的扩展曲线 |
| **P3（水平扩展）** | Nginx / LB 后多实例无状态 API 扩容 | API 已是纯 CPU-bound，数据库还有 5×+ 吞吐余量 | 线性拉升至 3,000+ RPS |

---

## 7. 仓库归档与延伸阅读

- 架构决策记录：[0002-paradedb-bm25-search.md](../adr/0002-paradedb-bm25-search.md)
- 10x 读写混合 A/B 报告：[2026-12-14-10x-ab-benchmark.md](./2026-12-14-10x-ab-benchmark.md)
- PostgreSQL 内核参数调优与消融报告：[2026-12-14-postgres-tuning-benchmark.md](./2026-12-14-postgres-tuning-benchmark.md)
- 生产/开发数据库配置：[`postgresql.prod.conf`](../../docker/postgres/postgresql.prod.conf) · [`postgresql.dev.conf`](../../docker/postgres/postgresql.dev.conf)
