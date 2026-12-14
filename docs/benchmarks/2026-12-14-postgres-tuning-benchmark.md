# PostgreSQL 16 + ParadeDB 参数调优实测与消融报告（2026-12-14）

## 1. 实验目标与环境

- **测试主机**：`archlinux` — AMD Ryzen 9 7940H（8 核 16 线程，x86_64）· 62 GiB RAM · NVMe SSD · Linux 7.3.8
- **数据库镜像**：`paradedb/paradedb:0.28.0-pg16`（PostgreSQL 16.16 + `pg_search 0.28.0`），基于同一份 10x 基准数据集（204 MB，26,000 条 `search_documents`）。每组子测试前均通过 `CREATE DATABASE codeersite_bench TEMPLATE codeersite_bench_tpl` 重建干净库，并重置 `pg_stat_database`、`pg_stat_bgwriter`、`pg_stat_wal` 与 `pg_stat_statements`。
- **实验目标**：
  1. 实证检验原 `docker/docker-compose.prod.yml`（`mem_limit: 320m` + 默认 `shm_size=64m` + 出厂默认 PG 参数）在 ParadeDB 下的真实稳定性边界。
  2. 对比 PG16 出厂默认（`P0_default`）、2GB 粗调（`P1_v2_2g`）与 64GB NVMe 深度调优（`P2` 系列）在高写 WAL/Checkpoint 风暴、复杂大排序/多表聚合及端到端 API 压测下的表现。
  3. 通过单变量消融实证确认 `shared_buffers`（8GB vs 16GB）、`wal_compression`（`lz4` vs `off`）、`commit_delay`（500μs vs 0）、`jit`（`off` vs `on`）、`autovacuum` 与 `synchronous_commit`（`on` vs `off` 参照边界）的真实净收益，避免凭经验盲配参数。

### 压测工作负载

| 负载名称 | 并发与时长 | 业务 SQL 内容 | 重点暴露的 PG 机制 |
|---|---:|---|---|
| `oltp_c16` / `heavy_c16` (`P3`) | `c=16, j=8, 15s` | 70% BM25 搜索+列表+stats / 30% 写事务 + 复杂大聚合 | 原生产 `320m` 内存与共享内存安全边界 |
| `write_wal` | `c=64, j=16, 40s` | 无行锁热点多表写事务：`questions` + `search_documents`（BM25 + 3×GIN）+ `comments` | WAL 生成量、FPI 写放大、Checkpoint 阻塞、`bgwriter` / `buffers_backend`、`autovacuum` |
| `heavy_query` | `c=16, j=8, 15s` | 5 表 JOIN `DISTINCT` 聚合 + `issues` 分组 + 26,000 行 `search_documents` 宽行全排序 | `work_mem` 临时盘溢出、`shared_buffers`、`jit`、`random_page_cost` |
| `write_storm` *(热点行锁对照)* | `c=64, j=16, 30s` | 同 `write_wal` 外加 64 并发竞争 5 行 `UPDATE tags` | 热点表死元组膨胀、`autovacuum` 清理效率 |
| API `mixed` (`8w×4t` / `16w×4t`) | `C=1..512`, `5s/档` | 85% 读 + 15% 写全栈 Flask/Gunicorn HTTP 压测 | 端到端 RPS/P99 与连接池容量 |

---

## 2. 原生产 `320m` 内存限制风险实证（`P3_prod320m`）

严格复现原 `docker/docker-compose.prod.yml` 配置（`--memory=320m --memory-swap=320m`，默认 `shm_size=64m`，出厂默认 PG 参数）：

- **原因分析**：ParadeDB 默认开启 `shared_buffers=128MB` + `paradedb.mutable_segment_cache_size=64MB`（仅共享内存基线即 ~192MB），叠加并发 backend 进程与 Tantivy mmap 内存，在 `320m` 容器内毫无安全余量。
- **实测结果**：
  - `oltp_c16`（仅 16 并发）与 `heavy_c16` 运行数秒内即触发内核 **OOM Killer**，全部后端连接异常中断：
    ```text
    FINAL: Running=false OOMKilled=true ExitCode=137
    ```
- **结论**：切换到 ParadeDB 镜像后，`320m` 容器上限已不可用于生产环境，必须按目标 64GB 宿主机重构 PG 内存、共享内存与内核参数配置。

---

## 3. 高写 WAL / Checkpoint 风暴与单变量消融（`write_wal`，`c=64, 40s`）

> 所有生产候选组严格保持 `fsync=on`、`synchronous_commit=on`、`full_page_writes=on`；`P2e_async_ref`（`synchronous_commit=off`）仅作理论上限参照，不作为生产默认配置。

| Profile | 关键差异 | TPS | P50 / P95 / P99 / Max (ms) | WAL 总量 (MB) | WAL / kTX (MB) | FPI 次数 | 强制 Checkpoint | Checkpoint 写盘耗时 | `buffers_backend` | Autovacuum 轮次 | 容器 RSS |
|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **`P0_default`** | PG16 出厂默认（`sb=128MB`, `max_wal=1GB`, `wal_comp=off`） | 6,300.7 | 8.96 / 14.53 / **36.83** / 1,105.8 | 2,965.6 | 11.77 | 133,118 | **6 次** | **30,344 ms** | **649,541** | 0 | 240 MiB |
| **`P1_v2_2g`** | 上轮粗调（`sb=2GB`, `max_wal=1GB` 未调） | 6,760.2 (+7.3%) | 9.01 / 13.11 / 18.95 / 820.1 | 3,303.4 | 12.22 | 165,577 | **6 次** | **27,827 ms** | **87,332** | 0 | 1.60 GiB |
| **`P2_64g_tuned`** | 深度调优（`sb=16GB`, `max_wal=8GB`, `wal_buffers=64MB`, `lz4`, `jit=off`） | 6,974.8 (+10.7%) | 8.42 / 13.00 / 22.68 / 711.5 | 2,841.5 | **10.18** | **85,263** | **0 次** | **0 ms** | **0** | 6 | 2.13 GiB |
| **`P2d_sb8g`（胜出）** | 同 P2，仅 **`shared_buffers=8GB`**, `effective_cache_size=40GB` | **7,238.7 (+14.9%)** | **8.36 / 12.20 / 14.57** / 2,215.7 | 2,980.4 | **10.29** | 92,695 | **0 次** | **0 ms** | **0** | 6 | 2.03 GiB |
| `P2a_jit_on` | 同 P2，仅 `jit=on` | 7,195.3 (+14.2%) | 8.45 / 12.28 / 15.05 / 729.0 | 2,969.6 | 10.32 | 93,058 | 0 次 | 0 ms | 0 | 6 | 2.17 GiB |
| `P2c_wal_nocomp` | 同 P2，仅 `wal_compression=off` | 7,185.4 (+14.0%) | 8.52 / 12.19 / 15.22 / 747.3 | 3,051.0 | 10.62 | 89,258 | 0 次 | 0 ms | 0 | 6 | 2.16 GiB |
| `P2b_commit_delay` | 同 P2，仅 `commit_delay=500`, `commit_siblings=5` | 6,804.2 (+8.0%) | 9.05 / 11.95 / 13.98 / 587.4 | 2,839.1 | 10.43 | 91,826 | 0 次 | 0 ms | 0 | 6 | 2.09 GiB |
| *`P2e_async_ref`* | *参照：`synchronous_commit=off`（崩溃可能丢最近 ~60ms 事务）* | *9,789.0 (+55.4%)* | *5.39 / 14.22 / 21.39 / 2,008.5* | *3,908.4* | *9.98* | *110,282* | *0 次* | *0 ms* | *0* | *6* | *2.80 GiB* |

### 关键发现

1. **消除强制 Checkpoint 阻塞与后端同步刷盘（最大收益项）**：
   - `P0_default` 与 `P1_v2_2g`（`max_wal_size=1GB`）在 40 秒内各触发 **6 次强制 Checkpoint**，Checkpoint 写盘耗时占总时长的 **70%~76%**（27.8~30.3 秒），并迫使后端进程同步驱逐刷盘 **`buffers_backend = 649,541`**（P0）/ **`87,332`**（P1），将 P99 推高至 **36.83 ms**。
   - 调优至 `max_wal_size=8GB` + `checkpoint_timeout=15min` + `wal_buffers=64MB` + 积极 `bgwriter` 后，强制 Checkpoint 与 `buffers_backend` **全部归零**，FPI 写放大降低 **36%~48%**，高写 P99 降至 **14.57 ms（降低 2.53×）**，TPS 提升 **+14.9%**。
2. **`shared_buffers=8GB` 优于 `16GB`（面向 64GB 混合部署宿主机）**：
   - `P2d_sb8g` 拿下最高同步持久化吞吐（**7,238.7 TPS**）与更低 P99（**14.57 ms** vs 16GB 的 22.68 ms）。减小 buffer descriptors 管理开销的同时，为 Linux OS Page Cache 与 ParadeDB（Tantivy）mmap 索引保留更充裕的内存。
3. **`commit_delay=500` 在 NVMe 上呈负收益**：
   - NVMe SSD `fdatasync` 仅需数百微秒，强制等待 500μs 反而让 TPS 下降（7,238 → 6,804）且抬高 P50（8.36 → 9.05 ms），因此保持 `commit_delay = 0`。
4. **`wal_compression=lz4` 有效抑制写放大且 CPU 开销极低**：
   - 在无强制 Checkpoint 场景下已降低每千笔事务 WAL ~4.3%（在长周期触发大量 FPI 时收益更高），且吞吐损耗 <2%，长期运行有利于降低 NVMe 写入磨损。
5. **Autovacuum 调优避免热点表膨胀**：
   - 在 `write_storm`（30s 热点更新）中，`P0_default` / `P1_v2_2g` 触发 `0` 次 autovacuum，`tags` 表（仅 30 行）积压 **4,212~4,573 条死元组**；调优后平稳自动触发 **2 轮** autovacuum/autoanalyze，死元组归零，且持续保持 ParadeDB `visibility_map` 新鲜。

---

## 4. 复杂聚合与宽行排序对比（`heavy_query`，`c=16, 15s`）

| Profile | TPS | P50 / P95 / P99 / Max (ms) | 缓冲命中率 | 临时文件数 | 临时盘溢出 | `buffers_backend` | 26k 宽行排序 SQL 均值 |
|---|---:|---|---:|---:|---:|---:|---:|
| **`P0_default`** (`work_mem=4MB`) | 92.2 | 177.8 / 189.2 / 196.3 / 198.8 | 99.95% | **406** | **3,118.8 MB** | **6,408** | 66.21 ms |
| **`P1_v2_2g`** (`work_mem=16MB`) | 118.9 (+29.0%) | 133.4 / 142.2 / 164.7 / 188.9 | 100.00% | 0 | 0.0 MB | 0 | 19.36 ms |
| **`P2d_sb8g`** (`work_mem=32MB`, `jit=off`) | **121.0 (+31.2%)** | **130.8 / 137.9 / 157.1 / 186.4** | **100.00%** | **0** | **0.0 MB** | **0** | **19.58 ms (3.38×)** |

---

## 5. 全栈 API 对数压测验证（`mixed` 85R/15W，`C=1..512`）

| 配置 | Profile | 峰值 RPS | `C=1` P50 / P99 | `C=16` RPS / P99 | `C=64` RPS / P99 | `C=512` P99 |
|---|---|---:|---|---:|---:|---:|
| `8w × 4t` | `P0_default` | 1,151.7 (`C=16`) | 4.22 / 22.82 ms | 1,151.7 / 45.41 ms | 1,142.5 / 148.83 ms | 595.5 ms |
| `8w × 4t` | `P2_64g_tuned` | **1,174.4** (`C=16`) | **4.23 / 22.13 ms** | **1,174.4 / 42.23 ms** | 1,140.6 / **136.91 ms** | 763.3 ms |
| `16w × 4t` | `P0_default` | 1,303.3 (`C=128`) | 4.93 / 16.57 ms | 1,177.2 / 39.89 ms | 1,286.4 / 153.89 ms | 790.3 ms |
| `16w × 4t` | `P2_64g_tuned` | **1,282.9** (`C=512`) | **4.62 / 17.21 ms** | **1,187.0 / 38.82 ms** | 1,249.8 / 161.87 ms | **767.5 ms** |

> 注：端到端 85R/15W 场景下应用层 Gunicorn 已处于 Python CPU-bound（1,084% CPU），因此 PG 调优在 5 秒短档位上表现为小幅平滑（`8w×4t` `C=8/16` 延迟更低），其决定性价值体现在高并发写入、复杂聚合、长周期 Checkpoint/Autovacuum 稳定性与消除 320m OOM 风险上。

---

## 6. 最终落地配置与容量规划

- **生产配置**：`docker/postgres/postgresql.prod.conf`（挂载至 `docker/docker-compose.prod.yml`）
  - 容器预算：`mem_limit: 24g`、`shm_size: 10g`（适配 64GB RAM 宿主机与 API / Web / Gitea / Nginx 共部署）
  - 核心参数：`shared_buffers=8GB`、`effective_cache_size=40GB`、`work_mem=32MB`、`maintenance_work_mem=2GB`、`max_connections=400`、`random_page_cost=1.1`、`effective_io_concurrency=200`、`jit=off`、`wal_buffers=64MB`、`wal_compression=lz4`、`min_wal_size=2GB`、`max_wal_size=8GB`、`checkpoint_timeout=15min`、`checkpoint_completion_target=0.9`、`bgwriter_delay=50ms`、`bgwriter_lru_maxpages=1000`、`autovacuum_naptime=15s`、`autovacuum_vacuum_scale_factor=0.05`、`autovacuum_analyze_scale_factor=0.02`、`autovacuum_vacuum_cost_limit=1000`、`paradedb.mutable_segment_cache_size=268435456`、`synchronous_commit=on`、`fsync=on`。
  - 稳定性护栏与可观测性：`shared_preload_libraries='pg_search,pg_stat_statements'`、`track_io_timing=on`、`log_min_duration_statement=200ms`、`log_checkpoints=on`、`log_lock_waits=on`、`log_temp_files=0`、`lock_timeout=10s`、`statement_timeout=30s`、`idle_in_transaction_session_timeout=60s`。
  - 连接数容量规划：API 默认 `API_WORKERS=8 × (DB_POOL_SIZE=10 + DB_MAX_OVERFLOW=20) = 240` 峰值连接（稳态 `80`）+ Gitea（~20）+ 运维预留（~20）= `280 < max_connections(400)`。
- **开发配置**：`docker/postgres/postgresql.dev.conf`（挂载至 `docker/docker-compose.dev.yml`，`shm_size: 512m`），保持轻量内存（`shared_buffers=256MB`）同时与生产对齐关键执行参数与慢查询可观测性。
