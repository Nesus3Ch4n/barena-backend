"""Merge de las ramas whatsapp (remoto) y eventos/telegram (local)

Revision ID: 021_merge_whatsapp_telegram
Revises: 019_whatsapp_outbox, 020_telegram_notificaciones
Create Date: 2026-12-06

Unifica las dos cabezas surgidas al integrar el trabajo local con main:
- 018_notificaciones_eventos -> 019_whatsapp_outbox (main)
- 019_eventos_soft_delete -> 020_telegram_notificaciones (local)
"""
from alembic import op

revision = "021_merge_whatsapp_telegram"
down_revision = ("019_whatsapp_outbox", "020_telegram_notificaciones")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
