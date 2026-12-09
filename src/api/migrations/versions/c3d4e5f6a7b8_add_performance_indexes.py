"""add performance composite and sort indexes

Revision ID: c3d4e5f6a7b8
Revises: 9a7f2c1d4e5f
Create Date: 2026-12-09 09:40:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "c3d4e5f6a7b8"
down_revision: Union[str, Sequence[str], None] = "9a7f2c1d4e5f"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema with composite and sort indexes for hot queries."""
    op.create_index(
        "ix_users_active_reputation",
        "users",
        ["is_active", sa.text("reputation DESC")],
        unique=False,
    )
    op.create_index(
        "ix_projects_created_at",
        "projects",
        [sa.text("created_at DESC")],
        unique=False,
    )
    op.create_index(
        "ix_projects_star_count",
        "projects",
        [sa.text("star_count DESC")],
        unique=False,
    )
    op.create_index(
        "ix_projects_updated_at",
        "projects",
        [sa.text("updated_at DESC")],
        unique=False,
    )
    op.create_index(
        "ix_questions_pinned_created",
        "questions",
        [sa.text("is_pinned DESC"), sa.text("created_at DESC")],
        unique=False,
    )
    op.create_index(
        "ix_questions_pinned_votes",
        "questions",
        [sa.text("is_pinned DESC"), sa.text("vote_count DESC")],
        unique=False,
    )
    op.create_index(
        "ix_questions_author_created",
        "questions",
        ["author_id", sa.text("created_at DESC")],
        unique=False,
    )
    op.create_index(
        "ix_answers_question_sort",
        "answers",
        [
            "question_id",
            sa.text("is_accepted DESC"),
            sa.text("vote_count DESC"),
            sa.text("created_at ASC"),
        ],
        unique=False,
    )
    op.create_index(
        "ix_comments_target_created",
        "comments",
        ["target_type", "target_id", sa.text("created_at ASC")],
        unique=False,
    )
    op.create_index(
        "ix_issues_project_created",
        "issues",
        ["project_id", sa.text("created_at DESC")],
        unique=False,
    )
    op.create_index(
        "ix_issues_project_status",
        "issues",
        ["project_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_search_documents_created_at",
        "search_documents",
        [sa.text("created_at DESC")],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_search_documents_created_at", table_name="search_documents")
    op.drop_index("ix_issues_project_status", table_name="issues")
    op.drop_index("ix_issues_project_created", table_name="issues")
    op.drop_index("ix_comments_target_created", table_name="comments")
    op.drop_index("ix_answers_question_sort", table_name="answers")
    op.drop_index("ix_questions_author_created", table_name="questions")
    op.drop_index("ix_questions_pinned_votes", table_name="questions")
    op.drop_index("ix_questions_pinned_created", table_name="questions")
    op.drop_index("ix_projects_updated_at", table_name="projects")
    op.drop_index("ix_projects_star_count", table_name="projects")
    op.drop_index("ix_projects_created_at", table_name="projects")
    op.drop_index("ix_users_active_reputation", table_name="users")
