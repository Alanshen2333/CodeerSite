import re
from typing import List, Optional
from app.extensions import db
from app.models.tag import Tag


class TagService:
    @staticmethod
    def get_or_create_tags(tag_names: List[str]) -> List[Tag]:
        """Get existing tags by name or create new ones. Returns the list of Tag objects."""
        tags = []
        for name in tag_names:
            name = name.strip().lower()
            if not name:
                continue
            # Try to find existing
            tag = Tag.query.filter_by(name=name).first()
            if not tag:
                # Generate a unique slug
                slug = TagService._slugify(name)
                # Ensure slug uniqueness
                base_slug = slug
                counter = 1
                while Tag.query.filter_by(slug=slug).first():
                    slug = f"{base_slug}-{counter}"
                    counter += 1
                tag = Tag(name=name, slug=slug)
                db.session.add(tag)
                db.session.flush()
            tags.append(tag)
        return tags

    @staticmethod
    def get_tags(sort_by: str = "popular", page: int = 1, per_page: int = 36):
        """Get paginated tags."""
        query = Tag.query
        if sort_by == "popular":
            query = query.order_by(Tag.usage_count.desc())
        elif sort_by == "name":
            query = query.order_by(Tag.name.asc())
        else:
            query = query.order_by(Tag.created_at.desc())
        return query.paginate(page=page, per_page=per_page, error_out=False)

    @staticmethod
    def search_tags(q: str, limit: int = 10) -> List[Tag]:
        """Search tags by name prefix."""
        return (
            Tag.query.filter(Tag.name.ilike(f"{q}%"))
            .order_by(Tag.usage_count.desc())
            .limit(limit)
            .all()
        )

    @staticmethod
    def get_tag_by_slug(slug: str) -> Optional[Tag]:
        return Tag.query.filter_by(slug=slug).first()

    @staticmethod
    def update_usage_counts(tag_ids: List[str]):
        """批量重算指定标签的 usage_count（单条 GROUP BY + 按 tag_id 升序更新防死锁）。"""
        from app.models.question import question_tags

        unique_ids = sorted(set(tag_ids))
        if not unique_ids:
            return

        rows = (
            db.session.query(
                question_tags.c.tag_id,
                db.func.count(question_tags.c.question_id),
            )
            .filter(question_tags.c.tag_id.in_(unique_ids))
            .group_by(question_tags.c.tag_id)
            .all()
        )
        counts = {tid: cnt for tid, cnt in rows}
        tags_by_id = {
            t.id: t for t in db.session.query(Tag).filter(Tag.id.in_(unique_ids)).all()
        }
        for tid in unique_ids:
            tag = tags_by_id.get(tid)
            if tag:
                tag.usage_count = counts.get(tid, 0)

    @staticmethod
    def adjust_usage_counts(tag_ids: List[str], delta: int) -> None:
        """按升序原子增减标签 usage_count，避免全量 COUNT 扫描与并发多标签 AB-BA 死锁。"""
        from app.services.atomic_counter import AtomicCounter

        unique_ids = sorted(set(tag_ids))
        for tid in unique_ids:
            AtomicCounter.adjust(Tag, tid, "usage_count", delta)

    @classmethod
    def create_tag(
        cls, name: str, description: str = None, color: str = "#1677ff"
    ) -> Tag:
        """创建新标签。名称查重，自动生成 slug。"""
        name = name.strip().lower()
        existing = Tag.query.filter_by(name=name).first()
        if existing:
            raise ValueError("Tag already exists.")
        slug = cls._slugify(name)
        tag = Tag(name=name, slug=slug, description=description, color=color)
        db.session.add(tag)
        db.session.commit()
        return tag

    @classmethod
    def _slugify(cls, name: str) -> str:
        """Convert tag name to URL-safe slug."""
        slug = re.sub(r"[^\w\s-]", "", name.lower())
        slug = re.sub(r"[\s_]+", "-", slug)
        return slug.strip("-") or "tag"
