"""Добавляет сохранённые данные вакансии для избранного.

Revision ID: 93eb916_vacancy_data
Revises: 7d23ab969d71
Create Date: 2026-12-25
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "93eb916_vacancy_data"
down_revision: Union[str, Sequence[str], None] = "7d23ab969d71"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Добавляет JSON-поле с данными вакансии."""
    op.add_column(
        "vacancy_actions",
        sa.Column(
            "vacancy_data",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=True,
        ),
    )


def downgrade() -> None:
    """Удаляет JSON-поле с данными вакансии."""
    op.drop_column("vacancy_actions", "vacancy_data")
