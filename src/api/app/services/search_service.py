import logging
from datetime import datetime, timezone

from sqlalchemy import func, literal_column, or_, text

from app.extensions import db
from app.models.search_document import SearchDocument

logger = logging.getLogger(__name__)

# tsvector 配置：必须用 regconfig 字面量。
# 直接传字符串会被 psycopg 绑成 VARCHAR 参数，PG 无法解析
# plainto_tsquery(varchar, varchar)（varchar→regconfig 非隐式转换）。
_SIMPLE_CFG = literal_column("'simple'::regconfig")

BM25_INDEX_NAME = "ix_search_documents_bm25"


class SearchService:
    """PostgreSQL 全文搜索服务。

    - 主路径（ParadeDB pg_search 可用）：走 BM25 倒排索引 + chinese_compatible 分词，
      支持真实 BM25 打分、标题 boost、Segment Pruning 与单查询下推精确计数。
    - 降级路径（原生 PG 无 pg_search）：回退到 tsvector + pg_trgm ILIKE。
    """

    INDEXED_TYPES = ("question", "answer", "issue", "project")

    # 按数据库 URL 缓存 BM25 索引可用状态，避免每次搜索额外查系统表
    _bm25_available_cache: dict[str, bool] = {}

    @classmethod
    def reset_bm25_cache(cls) -> None:
        """清空 BM25 可用性探测缓存（主要用于测试切换 schema 时）。"""
        cls._bm25_available_cache.clear()

    @classmethod
    def _has_bm25_index(cls) -> bool:
        """检查当前数据库是否存在 ParadeDB BM25 搜索索引（结果按连接串缓存）。"""
        cache_key = str(db.engine.url)
        cached = cls._bm25_available_cache.get(cache_key)
        if cached is not None:
            return cached
        try:
            exists = bool(
                db.session.execute(
                    text(
                        "SELECT 1 FROM pg_indexes "
                        "WHERE schemaname = 'public' AND indexname = :idx_name"
                    ),
                    {"idx_name": BM25_INDEX_NAME},
                ).scalar()
            )
        except Exception:
            exists = False
        cls._bm25_available_cache[cache_key] = exists
        return exists

    @staticmethod
    def _escape_ilike(s: str) -> str:
        """转义 ILIKE 通配符 % _ \\，防止用户输入干扰模式匹配。"""
        return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    @staticmethod
    def _build_search_text(title: str, tags: list[str] | None, body_text: str) -> str:
        """组合标题、标签与正文供 BM25 跨字段联合检索。"""
        parts = [p for p in (title or "", " ".join(tags or []), body_text or "") if p]
        return " ".join(parts)

    @staticmethod
    def index_document(
        doc_id: str,
        source_type: str,
        title: str,
        body_text: str,
        tags: list[str] | None = None,
        created_at: datetime | None = None,
        extra: dict | None = None,
    ):
        """索引/更新文档。只 flush 不 commit，由调用方事务统一提交。"""
        doc = SearchDocument.query.filter_by(
            doc_id=doc_id, source_type=source_type
        ).first()

        if created_at is None:
            created_at = datetime.now(timezone.utc)

        clean_title = title or ""
        clean_body = body_text or ""
        clean_tags = tags or []
        tag_text = " ".join(clean_tags)
        combined = SearchService._build_search_text(clean_title, clean_tags, clean_body)

        if doc:
            doc.title = clean_title
            doc.body_text = clean_body
            doc.search_text = combined
            doc.tags = clean_tags
            doc.extra = extra or {}
            doc.created_at = created_at
        else:
            doc = SearchDocument(
                doc_id=doc_id,
                source_type=source_type,
                title=clean_title,
                body_text=clean_body,
                search_text=combined,
                tags=clean_tags,
                extra=extra or {},
                created_at=created_at,
            )
            db.session.add(doc)

        # 保持维护 tsvector（用于原生 PG 降级路径兼容）
        doc.search_vector = (
            func.setweight(
                func.to_tsvector(_SIMPLE_CFG, func.coalesce(clean_title, "")),
                literal_column("'A'::\"char\""),
            )
            .op("||")(
                func.setweight(
                    func.to_tsvector(_SIMPLE_CFG, func.coalesce(tag_text, "")),
                    literal_column("'B'::\"char\""),
                )
            )
            .op("||")(
                func.setweight(
                    func.to_tsvector(_SIMPLE_CFG, func.coalesce(clean_body, "")),
                    literal_column("'C'::\"char\""),
                )
            )
        )

        db.session.flush()

    @staticmethod
    def remove_document(doc_id: str, source_type: str):
        """从索引中移除文档。不 commit，由调用方事务统一提交。"""
        doc = SearchDocument.query.filter_by(
            doc_id=doc_id, source_type=source_type
        ).first()
        if doc:
            db.session.delete(doc)
            db.session.flush()

    @classmethod
    def _search_bm25(
        cls, q_clean: str, valid_type: str | None, page: int, per_page: int
    ) -> dict:
        """ParadeDB BM25 搜索主路径：单查询 Top-K + 精确计数下推，零临时盘溢出。"""
        where_clauses = [
            "(search_text &&& CAST(:q AS text) OR title &&& (CAST(:q AS text)::pdb.boost(3)))"
        ]
        params: dict = {
            "q": q_clean,
            "limit": per_page,
            "offset": (page - 1) * per_page,
        }
        if valid_type:
            where_clauses.append("source_type = :source_type")
            params["source_type"] = valid_type

        where_sql = " AND ".join(where_clauses)

        rows = db.session.execute(
            text(
                f"""
                SELECT doc_id,
                       source_type,
                       title,
                       left(body_text, 200) AS body_text,
                       tags,
                       created_at,
                       extra,
                       count(*) OVER() AS _total
                FROM search_documents
                WHERE {where_sql}
                ORDER BY pdb.score(id) DESC, created_at DESC
                LIMIT :limit OFFSET :offset
                """
            ),
            params,
        ).mappings().all()

        if rows:
            total = int(rows[0]["_total"])
        elif page > 1:
            total = int(
                db.session.execute(
                    text(f"SELECT count(*) FROM search_documents WHERE {where_sql}"),
                    params,
                ).scalar()
                or 0
            )
        else:
            total = 0

        items = [
            {
                "doc_id": r["doc_id"],
                "source_type": r["source_type"],
                "title": r["title"],
                "body_text": r["body_text"] or "",
                "tags": r["tags"] or [],
                "created_at": r["created_at"].isoformat() if r["created_at"] else None,
                "extra": r["extra"] or {},
            }
            for r in rows
        ]
        pages = (total + per_page - 1) // per_page
        return {"items": items, "total": total, "page": page, "pages": pages}

    @classmethod
    def _search_fallback(
        cls, q_clean: str | None, valid_type: str | None, page: int, per_page: int
    ) -> dict:
        """标准 PostgreSQL 降级路径或无关键词最新文档浏览路径。"""
        base_query = db.session.query(SearchDocument)
        if valid_type:
            base_query = base_query.filter(SearchDocument.source_type == valid_type)

        if q_clean:
            escaped = cls._escape_ilike(q_clean)
            tsq = func.plainto_tsquery(_SIMPLE_CFG, q_clean)
            condition = or_(
                SearchDocument.search_vector.op("@@")(tsq),
                SearchDocument.title.ilike(f"%{escaped}%", escape="\\"),
                SearchDocument.body_text.ilike(f"%{escaped}%", escape="\\"),
            )
            base_query = base_query.filter(condition)
            ordered_query = base_query.order_by(
                (
                    func.ts_rank_cd(SearchDocument.search_vector, tsq)
                    + func.similarity(SearchDocument.title, q_clean) * 0.3
                ).desc(),
                SearchDocument.created_at.desc(),
            )
        else:
            ordered_query = base_query.order_by(SearchDocument.created_at.desc())

        rows = (
            ordered_query.offset((page - 1) * per_page)
            .limit(per_page)
            .all()
        )
        total = base_query.count()

        items = [
            {
                "doc_id": d.doc_id,
                "source_type": d.source_type,
                "title": d.title,
                "body_text": (d.body_text or "")[:200],
                "tags": d.tags or [],
                "created_at": d.created_at.isoformat() if d.created_at else None,
                "extra": d.extra or {},
            }
            for d in rows
        ]
        pages = (total + per_page - 1) // per_page
        return {"items": items, "total": total, "page": page, "pages": pages}

    @classmethod
    def search(
        cls, q: str, source_type: str | None = None, page: int = 1, per_page: int = 20
    ) -> dict:
        """全文搜索，返回结构保持 100% API 兼容。"""
        empty = {"items": [], "total": 0, "page": page, "pages": 0}

        try:
            valid_type = (
                source_type if source_type and source_type in cls.INDEXED_TYPES else None
            )
            q_clean = q.strip() if q else ""

            if q_clean and cls._has_bm25_index():
                return cls._search_bm25(q_clean, valid_type, page, per_page)
            return cls._search_fallback(q_clean or None, valid_type, page, per_page)
        except Exception:
            logger.exception("Search error")
            return empty
