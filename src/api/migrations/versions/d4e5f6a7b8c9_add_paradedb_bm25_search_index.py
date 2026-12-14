"""add ParadeDB BM25 search index and combined search_text column

Revision ID: d4e5f6a7b8c9
Revises: c3d4e5f6a7b8
Create Date: 2026-12-14 12:30:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "d4e5f6a7b8c9"
down_revision = "c3d4e5f6a7b8"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "search_documents",
        sa.Column("search_text", sa.Text(), nullable=False, server_default=""),
    )

    # 回填存量文档的 search_text = title + tags + body_text
    op.execute(
        sa.text(
            """
            UPDATE search_documents
            SET search_text = trim(
                coalesce(title, '') || ' ' ||
                coalesce(
                    CASE WHEN json_typeof(tags) = 'array'
                         THEN (
                             SELECT string_agg(elem, ' ')
                             FROM json_array_elements_text(tags) AS elem
                         )
                         ELSE ''
                    END,
                    ''
                ) || ' ' ||
                coalesce(body_text, '')
            )
            """
        )
    )

    # 仅在 PostgreSQL 实例安装有 pg_search（ParadeDB）扩展时创建 BM25 索引；
    # 未升级镜像的旧本地环境安全跳过，由 SearchService 自动降级。
    conn = op.get_bind()
    has_pg_search = conn.execute(
        sa.text(
            "SELECT 1 FROM pg_available_extensions WHERE name = 'pg_search'"
        )
    ).scalar()

    if has_pg_search:
        op.execute(sa.text("CREATE EXTENSION IF NOT EXISTS pg_search"))
        op.execute(
            sa.text(
                """
                CREATE INDEX IF NOT EXISTS ix_search_documents_bm25
                ON search_documents
                USING bm25 (
                    id,
                    (source_type::pdb.literal),
                    (title::pdb.chinese_compatible),
                    (search_text::pdb.chinese_compatible),
                    created_at
                )
                """
            )
        )


def downgrade():
    op.execute(sa.text("DROP INDEX IF EXISTS ix_search_documents_bm25"))
    op.drop_column("search_documents", "search_text")
