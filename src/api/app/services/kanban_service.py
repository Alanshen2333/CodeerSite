import hashlib
from typing import List, Optional

from sqlalchemy import text
from sqlalchemy.orm import selectinload

from app.extensions import db
from app.models.issue import Issue
from app.models.kanban_card import KanbanCard
from app.models.kanban_column import KanbanColumn


class KanbanService:
    @staticmethod
    def _board_lock_key(project_id: str) -> int:
        """为项目看板生成稳定的 60-bit 事务级 advisory lock key。"""
        return int(hashlib.md5(f"kanban:{project_id}".encode()).hexdigest()[:15], 16)

    @staticmethod
    def _lock_project_board(project_id: str) -> None:
        """对单个项目的看板加事务级排他锁，消除跨列拖拽 AB-BA 死锁与位序竞态。"""
        db.session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": KanbanService._board_lock_key(project_id)},
        )

    @staticmethod
    def _card_with_issue_options():
        return (
            selectinload(KanbanCard.issue).selectinload(Issue.author),
            selectinload(KanbanCard.issue).selectinload(Issue.assignee),
            selectinload(KanbanCard.issue).selectinload(Issue.milestone),
            selectinload(KanbanCard.issue).selectinload(Issue.tags),
        )

    # -- Columns --
    @staticmethod
    def create_column(project_id: str, title: str) -> KanbanColumn:
        KanbanService._lock_project_board(project_id)
        max_pos = (
            db.session.query(db.func.max(KanbanColumn.position))
            .filter_by(project_id=project_id)
            .scalar()
        )
        col = KanbanColumn(
            project_id=project_id,
            title=title,
            position=(max_pos + 1) if max_pos is not None else 0,
        )
        db.session.add(col)
        db.session.commit()
        return col

    @staticmethod
    def update_column(column: KanbanColumn, title: str = None) -> KanbanColumn:
        if title is not None:
            column.title = title
        db.session.commit()
        return column

    @staticmethod
    def delete_column(column: KanbanColumn):
        KanbanService._lock_project_board(column.project_id)
        db.session.delete(column)
        db.session.commit()

    @staticmethod
    def get_column(column_id: str) -> Optional[KanbanColumn]:
        return db.session.get(KanbanColumn, column_id)

    @staticmethod
    def get_columns(project_id: str) -> List[KanbanColumn]:
        return (
            KanbanColumn.query.filter_by(project_id=project_id)
            .order_by(KanbanColumn.position.asc())
            .all()
        )

    @staticmethod
    def get_columns_with_cards(
        project_id: str,
    ) -> list[tuple[KanbanColumn, list[KanbanCard]]]:
        """一次性查询项目看板列与卡片并级联预加载关联 Issue，消除 N+1。"""
        columns = KanbanService.get_columns(project_id)
        if not columns:
            return []
        col_ids = [c.id for c in columns]
        cards = (
            KanbanCard.query.options(*KanbanService._card_with_issue_options())
            .filter(KanbanCard.column_id.in_(col_ids))
            .order_by(KanbanCard.position.asc())
            .all()
        )
        cards_by_col: dict[str, list[KanbanCard]] = {cid: [] for cid in col_ids}
        for card in cards:
            cards_by_col[card.column_id].append(card)
        return [(c, cards_by_col[c.id]) for c in columns]

    @staticmethod
    def reorder_columns(project_id: str, column_ids: List[str]):
        """Update column positions based on ordered list of IDs.

        校验传入的 column_ids 与项目实际列完全一致（数量、元素），
        不允许缺失、重复或混入其他项目的列 ID。
        """
        KanbanService._lock_project_board(project_id)
        existing = KanbanService.get_columns(project_id)
        existing_by_id = {c.id: c for c in existing}
        existing_ids = set(existing_by_id.keys())

        if len(column_ids) != len(existing_ids):
            raise ValueError("column_ids 数量与项目实际列数不一致。")
        if len(set(column_ids)) != len(column_ids):
            raise ValueError("column_ids 包含重复 ID。")
        if set(column_ids) != existing_ids:
            raise ValueError("column_ids 包含不属于本项目的列 ID 或缺少部分列。")

        for pos, col_id in enumerate(column_ids):
            col = existing_by_id[col_id]
            if col.position != pos:
                col.position = pos
        db.session.commit()

    # -- Cards --
    @staticmethod
    def create_card(column_id: str, title: str, issue_id: str = None) -> KanbanCard:
        col = db.session.get(KanbanColumn, column_id)
        if col:
            KanbanService._lock_project_board(col.project_id)
        max_pos = (
            db.session.query(db.func.max(KanbanCard.position))
            .filter_by(column_id=column_id)
            .scalar()
        )
        card = KanbanCard(
            column_id=column_id,
            title=title,
            issue_id=issue_id,
            position=(max_pos + 1) if max_pos is not None else 0,
        )
        db.session.add(card)
        db.session.commit()
        return (
            KanbanCard.query.options(*KanbanService._card_with_issue_options())
            .filter_by(id=card.id)
            .first()
            or card
        )

    @staticmethod
    def update_card(card: KanbanCard, title: str = None) -> KanbanCard:
        if title is not None:
            card.title = title
        db.session.commit()
        return (
            KanbanCard.query.options(*KanbanService._card_with_issue_options())
            .filter_by(id=card.id)
            .first()
            or card
        )

    @staticmethod
    def delete_card(card: KanbanCard):
        col = db.session.get(KanbanColumn, card.column_id)
        if col:
            KanbanService._lock_project_board(col.project_id)
        db.session.delete(card)
        db.session.commit()

    @staticmethod
    def move_card(card: KanbanCard, target_column_id: str, target_position: int):
        """Move a card to a different column and/or position.

        通过项目级事务锁串行化同看板内的并发移动，杜绝跨列移动 AB-BA 死锁与空洞。
        target_position 会 clamp 到 [0, 目标列卡片数]（跨列）或
        [0, 当前列卡片数 - 1]（同列）。
        """
        target_col = db.session.get(KanbanColumn, target_column_id)
        if not target_col:
            raise ValueError("Target column not found.")

        # 拿锁后再刷新卡片状态，避免并发移动读到过期的 old_column_id / position
        KanbanService._lock_project_board(target_col.project_id)
        db.session.refresh(card)

        old_column_id = card.column_id
        if old_column_id != target_column_id:
            old_col = db.session.get(KanbanColumn, old_column_id)
            if old_col and old_col.project_id != target_col.project_id:
                raise ValueError("Cannot move card across projects.")

        col_ids = (
            [target_column_id]
            if old_column_id == target_column_id
            else [old_column_id, target_column_id]
        )
        affected_cards = (
            KanbanCard.query.filter(KanbanCard.column_id.in_(col_ids))
            .order_by(KanbanCard.position.asc(), KanbanCard.id.asc())
            .all()
        )

        if old_column_id == target_column_id:
            remaining = [c for c in affected_cards if c.id != card.id]
            clamped_pos = max(0, min(target_position, len(remaining)))
            remaining.insert(clamped_pos, card)
            for idx, c in enumerate(remaining):
                if c.position != idx:
                    c.position = idx
        else:
            old_cards = [
                c for c in affected_cards if c.column_id == old_column_id and c.id != card.id
            ]
            target_cards = [
                c for c in affected_cards if c.column_id == target_column_id and c.id != card.id
            ]
            clamped_pos = max(0, min(target_position, len(target_cards)))
            card.column_id = target_column_id
            target_cards.insert(clamped_pos, card)

            for idx, c in enumerate(old_cards):
                if c.position != idx:
                    c.position = idx
            for idx, c in enumerate(target_cards):
                if c.position != idx:
                    c.position = idx

        db.session.commit()
        return (
            KanbanCard.query.options(*KanbanService._card_with_issue_options())
            .filter_by(id=card.id)
            .first()
            or card
        )

    @staticmethod
    def get_card(card_id: str) -> Optional[KanbanCard]:
        return db.session.get(KanbanCard, card_id)

    @staticmethod
    def get_cards(column_id: str) -> List[KanbanCard]:
        return (
            KanbanCard.query.filter_by(column_id=column_id)
            .order_by(KanbanCard.position.asc())
            .all()
        )
