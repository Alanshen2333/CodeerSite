# ADR-0002: 采用 ParadeDB (`pg_search`) BM25 实现全文搜索

- 状态：Accepted
- 日期：2026-12-14
- 决策者：alan

## 背景

在移除 MongoDB 切换至 PostgreSQL 单一主存储后，全文搜索通过 `search_documents` 表的 `tsvector` + `pg_trgm` (`ILIKE`) 实现。在 10x 数据规模（26,000 条搜索文档，见 [10x A/B 压测报告](../benchmarks/2026-12-14-10x-ab-benchmark.md)）的高并发读写混合压测中，原生方案暴露出两个结构性瓶颈：

1. **中文 2 字词无法命中 `pg_trgm` 索引**：`pg_trgm` 基于 3-gram，长度 `< 3` 的中文查询（如“索引”“性能”“并发”）被迫退化为全表 `Seq Scan`（26,000 行耗时 ~53 ms）。
2. **高频词排序 + 精确计数引发磁盘溢出**：`count(*) OVER()` 在宽行结果集上超出 `work_mem=16MB`，单次查询 `python` 耗时达 **458 ms**，50 秒压测产生 **10.4–11.7 GB** 临时盘溢出，占全库 SQL 执行时间的 **97.7%**，将 16 核机器的整站吞吐锁死在 ~365 RPS。

同时，我们评估了是否恢复早期的 MongoDB 双 DB 方案或引入独立搜索引擎。

## 备选方案评估

| 方案 | 核心权衡 | 结论 |
|---|---|---|
| 自托管 MongoDB (`$text` + `$regex`) | 社区版无 Lucene/Atlas Search，不支持中文分词，中文退化为 `$regex` 全表扫描；且丢失同事务一致性、运维与内存翻倍 | **拒绝** |
| 原生 PG + Python CJK 预分词 | 零新镜像，但 PG GIN 不保存 IDF，百万级高频词仍缺 Block-Max 剪枝，排序质量与上限受限 | 保留为降级路径 |
| **ParadeDB (`pg_search`, PG 内嵌 Rust Tantivy)** | **保留 PG 单主存储与同事务 ACID 强一致**；原生支持 BM25、Block-Max Top-K 剪枝、Segment 计数下推、`chinese_compatible` 中文分词；仅替换 PG 镜像 | **采纳** |
| PG + Meilisearch | 隔离搜索 CPU/IO、延迟极低，但需维护第二套存储与 outbox 异步同步，当前阶段过重 | 后续千万级规模再考虑 |

## 决策

1. **镜像升级**：将 `docker/docker-compose.dev.yml`、`docker/docker-compose.prod.yml` 与 `.github/workflows/ci.yml` 中的 PostgreSQL 镜像切换至锁定版本 `paradedb/paradedb:0.28.0-pg16`（实测 10x 下容器内存 350.5 MiB，未高于原 `postgres:16-alpine` 的 425.2 MiB）。
2. **模型与索引**：
   - `search_documents` 新增 `search_text` 列（组合 `title + tags + body_text`），支持跨字段联合 AND 检索。
   - Alembic 迁移 `d4e5f6a7b8c9` 创建 BM25 索引 `ix_search_documents_bm25`：
     - `source_type::pdb.literal`（支持 `source_type = :type` 下推与 Segment 剪枝）
     - `title::pdb.chinese_compatible`（配合 `::pdb.boost(3)` 提升标题权重）
     - `search_text::pdb.chinese_compatible`（配合 `&&&` 保持多词严格 AND 语义）
     - `created_at`（次级排序字段）
3. **优雅降级兼容**：
   - 迁移与 `tests/conftest.py` 均通过 `pg_available_extensions` 检测 `pg_search` 是否可用；若旧开发机仍运行标准 `postgres:16-alpine`，迁移安全跳过 BM25 建索引，`SearchService` 自动降级回原生 `tsvector + ILIKE`（并拆离 `WindowAgg` 防止磁盘溢出），保持 100% API 与测试兼容。
4. **实测收益（10x A/B 对照）**：
   - `GET /api/search` 单并发平均耗时 **164.7 ms → 3.61 ms（45.6×）**，P95 **481.0 ms → 4.73 ms（101.7×）**，临时盘溢出 **10.8 GB → 0 GB**。
   - 配合同期落地的 `KanbanService` 项目级事务锁防死锁与写路径减负，整站 `8w×4t` 读写混合峰值从 **365.1 → 1,157.4 RPS（3.17×）**，`16w×4t` 从 **322.3（27 死锁）→ 1,221.2 RPS（0 死锁，3.79×）**。
