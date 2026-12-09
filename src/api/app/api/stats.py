from flask import Blueprint, jsonify
from sqlalchemy import func, select
from app.extensions import db
from app.models.question import Question
from app.models.answer import Answer
from app.models.project import Project
from app.models.user import User

stats_bp = Blueprint("stats", __name__)


@stats_bp.route("", methods=["GET"])
def get_public_stats():
    """公开统计端点 — 首页统计卡片使用。"""
    row = db.session.execute(
        select(
            select(func.count(Question.id)).scalar_subquery().label("questions"),
            select(func.count(Answer.id)).scalar_subquery().label("answers"),
            select(func.count(Project.id)).scalar_subquery().label("projects"),
            select(func.count(User.id)).scalar_subquery().label("users"),
        )
    ).one()
    return jsonify(
        questions=row.questions or 0,
        answers=row.answers or 0,
        projects=row.projects or 0,
        users=row.users or 0,
    ), 200
