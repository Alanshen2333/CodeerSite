import hashlib
import re
from typing import Optional

from sqlalchemy import func, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app.extensions import db
from app.models.project import Project
from app.models.project_member import ProjectMember
from app.models.star import Star
from app.services.atomic_counter import AtomicCounter
from app.services.search_service import SearchService

MAX_SLUG_RETRIES = 100


class ProjectService:
    @staticmethod
    def create_project(
        owner_id: str, name: str, description: str = None, visibility: str = "public"
    ) -> Project:
        """创建项目；slug 冲突时依赖唯一约束重试，避免先查后插的竞态。"""
        base_slug = ProjectService._generate_slug(name)
        project = None

        for attempt in range(MAX_SLUG_RETRIES):
            slug = base_slug if attempt == 0 else f"{base_slug}-{attempt}"
            project = Project(
                name=name.strip(),
                slug=slug,
                description=description,
                owner_id=owner_id,
                visibility=visibility,
            )
            db.session.add(project)
            try:
                db.session.flush()
                break
            except IntegrityError:
                db.session.rollback()
                if attempt == MAX_SLUG_RETRIES - 1:
                    raise

        # Owner becomes member with "owner" role
        member = ProjectMember(project_id=project.id, user_id=owner_id, role="owner")
        db.session.add(member)
        ProjectService._index_to_search(project)
        db.session.commit()
        return project

    @staticmethod
    def update_project(
        project: Project,
        name: str = None,
        description: str = None,
        visibility: str = None,
    ) -> Project:
        if name is not None:
            project.name = name.strip()
        if description is not None:
            project.description = description
        if visibility is not None:
            project.visibility = visibility
        ProjectService._index_to_search(project)
        db.session.commit()
        return project

    @staticmethod
    def delete_project(project: Project):
        ProjectService._remove_from_search(project)
        db.session.delete(project)
        db.session.commit()

    @staticmethod
    def get_project(project_id: str = None, slug: str = None) -> Optional[Project]:
        if project_id:
            return (
                Project.query.options(selectinload(Project.owner))
                .filter_by(id=project_id)
                .first()
            )
        if slug:
            return (
                Project.query.options(selectinload(Project.owner))
                .filter_by(slug=slug)
                .first()
            )
        return None

    @staticmethod
    def get_projects(
        page: int = 1, per_page: int = 20, sort: str = "newest", visibility: str = None
    ):
        query = Project.query.options(selectinload(Project.owner))
        if visibility:
            query = query.filter_by(visibility=visibility)

        if sort == "stars":
            query = query.order_by(Project.star_count.desc())
        elif sort == "active":
            query = query.order_by(Project.updated_at.desc())
        else:
            query = query.order_by(Project.created_at.desc())

        return query.paginate(page=page, per_page=per_page, error_out=False)

    @staticmethod
    def get_user_projects(user_id: str, page: int = 1, per_page: int = 20):
        """Get projects where user is a member."""
        member_project_ids = (
            db.session.query(ProjectMember.project_id)
            .filter_by(user_id=user_id)
            .subquery()
        )
        return (
            Project.query.options(selectinload(Project.owner))
            .filter(Project.id.in_(member_project_ids))
            .order_by(Project.updated_at.desc())
            .paginate(page=page, per_page=per_page, error_out=False)
        )

    @staticmethod
    def get_projects_counts(
        project_ids: list[str],
    ) -> tuple[dict[str, int], dict[str, int]]:
        """批量统计项目的成员数与 Issue 数，避免列表序列化 N+1 查询。"""
        if not project_ids:
            return {}, {}
        from app.models.issue import Issue

        member_rows = (
            db.session.query(ProjectMember.project_id, func.count(ProjectMember.id))
            .filter(ProjectMember.project_id.in_(project_ids))
            .group_by(ProjectMember.project_id)
            .all()
        )
        issue_rows = (
            db.session.query(Issue.project_id, func.count(Issue.id))
            .filter(Issue.project_id.in_(project_ids))
            .group_by(Issue.project_id)
            .all()
        )
        return dict(member_rows), dict(issue_rows)

    # -- Members --
    @staticmethod
    def add_member(
        project_id: str, user_id: str, role: str = "member"
    ) -> ProjectMember:
        existing = ProjectMember.query.filter_by(
            project_id=project_id, user_id=user_id
        ).first()
        if existing:
            raise ValueError("User is already a member.")

        member = ProjectMember(project_id=project_id, user_id=user_id, role=role)
        db.session.add(member)
        db.session.commit()
        return member

    @staticmethod
    def remove_member(project_id: str, user_id: str):
        member = ProjectMember.query.filter_by(
            project_id=project_id, user_id=user_id
        ).first()
        if not member:
            raise ValueError("Member not found.")
        if member.role == "owner":
            raise ValueError("Cannot remove the project owner.")
        db.session.delete(member)
        db.session.commit()

    @staticmethod
    def update_member_role(project_id: str, user_id: str, role: str) -> ProjectMember:
        member = ProjectMember.query.filter_by(
            project_id=project_id, user_id=user_id
        ).first()
        if not member:
            raise ValueError("Member not found.")
        if member.role == "owner":
            raise ValueError("Cannot change the owner's role.")
        member.role = role
        db.session.commit()
        return member

    @staticmethod
    def get_member(project_id: str, user_id: str) -> Optional[ProjectMember]:
        return ProjectMember.query.filter_by(
            project_id=project_id, user_id=user_id
        ).first()

    @staticmethod
    def get_members(project_id: str):
        return (
            ProjectMember.query.options(selectinload(ProjectMember.user))
            .filter_by(project_id=project_id)
            .order_by(ProjectMember.joined_at.asc())
            .all()
        )

    @staticmethod
    def get_user_role(project_id: str, user_id: str) -> Optional[str]:
        member = ProjectMember.query.filter_by(
            project_id=project_id, user_id=user_id
        ).first()
        return member.role if member else None

    # -- Star --
    @staticmethod
    def _star_lock_key(user_id: str, project_id: str) -> int:
        """为 (user, project) 生成稳定的 64-bit advisory lock key。"""
        s = f"{user_id}:{project_id}"
        return int(hashlib.md5(s.encode()).hexdigest()[:15], 16)

    @staticmethod
    def toggle_star(project: Project, user_id: str) -> bool:
        """切换 star。返回 True 表示已 star，False 表示已取消。

        真实去重靠 project_stars 表的 (user_id, project_id) 唯一约束；
        star_count 为反范式缓存，使用 AtomicCounter 原子增减。
        对 (user, project) 加 advisory lock 防止先查后写竞态。
        """
        lock_key = ProjectService._star_lock_key(user_id, project.id)
        db.session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key}
        )

        existing = Star.query.filter_by(user_id=user_id, project_id=project.id).first()
        if existing:
            db.session.delete(existing)
            AtomicCounter.adjust(Project, project.id, "star_count", -1)
            ProjectService._index_to_search(project)
            db.session.commit()
            AtomicCounter.refresh(project)
            return False

        star = Star(user_id=user_id, project_id=project.id)
        db.session.add(star)
        AtomicCounter.adjust(Project, project.id, "star_count", 1)
        ProjectService._index_to_search(project)
        db.session.commit()
        AtomicCounter.refresh(project)
        return True

    @staticmethod
    def is_starred(project_id: str, user_id: str) -> bool:
        return (
            db.session.query(Star.id)
            .filter_by(user_id=user_id, project_id=project_id)
            .first()
            is not None
        )

    @staticmethod
    def get_starred_project_ids(user_id: str, project_ids: list) -> set:
        """返回 project_ids 中当前用户已 star 的子集（用于列表页批量标注）。"""
        if not user_id or not project_ids:
            return set()
        rows = (
            db.session.query(Star.project_id)
            .filter(Star.user_id == user_id, Star.project_id.in_(project_ids))
            .all()
        )
        return {r[0] for r in rows}

    @staticmethod
    def _index_to_search(project: Project):
        SearchService.index_document(
            doc_id=project.id,
            source_type="project",
            title=project.name,
            body_text=(project.description or "")[:1000],
            created_at=project.created_at,
            extra={
                "slug": project.slug,
                "visibility": project.visibility,
                "star_count": project.star_count,
            },
        )

    @staticmethod
    def _remove_from_search(project: Project):
        SearchService.remove_document(project.id, "project")

    @staticmethod
    def _generate_slug(name: str) -> str:
        """生成基础 slug；唯一性由数据库唯一约束与 create_project 重试保证。"""
        slug = re.sub(r"[^\w\s-]", "", name.lower())
        slug = re.sub(r"[\s_]+", "-", slug)
        return slug.strip("-") or "project"
