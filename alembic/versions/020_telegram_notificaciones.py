"""Integración de notificaciones por Telegram

Revision ID: 020_telegram_notificaciones
Revises: 019_eventos_soft_delete_historial
Create Date: 2026-12-06

Defensiva: todo con IF NOT EXISTS / IF EXISTS.
"""
from alembic import op

revision = "020_telegram_notificaciones"
down_revision = "019_eventos_soft_delete"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE IF NOT EXISTS telegram_integraciones (
    id                    UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id               UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    chat_id               BIGINT NOT NULL,
    nombre_telegram       VARCHAR(120),
    username_telegram     VARCHAR(120),
    token_vinculacion     VARCHAR(64) UNIQUE,
    token_expira_en       TIMESTAMPTZ,
    token_usado           BOOLEAN NOT NULL DEFAULT false,
    notificaciones_activas BOOLEAN NOT NULL DEFAULT true,
    vinculado_en          TIMESTAMPTZ,
    actualizado_en        TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id)
);
CREATE INDEX IF NOT EXISTS idx_telegram_integraciones_token
    ON telegram_integraciones (token_vinculacion);
CREATE INDEX IF NOT EXISTS idx_telegram_integraciones_chat
    ON telegram_integraciones (chat_id);
    """)

    op.execute("""
CREATE TABLE IF NOT EXISTS telegram_notificaciones_pendientes (
    id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id        UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    partido_id     UUID REFERENCES partidos(id) ON DELETE SET NULL,
    torneo_id      UUID REFERENCES torneos(id) ON DELETE SET NULL,
    tipo           VARCHAR(30) NOT NULL,
    titulo         VARCHAR(200) NOT NULL,
    cuerpo         TEXT NOT NULL,
    programado_en  TIMESTAMPTZ NOT NULL,
    enviado        BOOLEAN NOT NULL DEFAULT false,
    enviado_en     TIMESTAMPTZ,
    intentos       INTEGER NOT NULL DEFAULT 0,
    ultimo_error   TEXT,
    chat_id        BIGINT,
    evento_id      VARCHAR(64) UNIQUE,  -- idempotencia: un evento = una notificación
    creado_en      TIMESTAMPTZ NOT NULL DEFAULT now(),
    actualizado_en TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_telegram_pendientes_programado
    ON telegram_notificaciones_pendientes (programado_en, enviado);
CREATE INDEX IF NOT EXISTS idx_telegram_pendientes_evento
    ON telegram_notificaciones_pendientes (evento_id);
CREATE INDEX IF NOT EXISTS idx_telegram_pendientes_usuario
    ON telegram_notificaciones_pendientes (user_id, enviado);
    """)

    op.execute("""
CREATE TABLE IF NOT EXISTS telegram_config (
    clave   VARCHAR(80) PRIMARY KEY,
    valor   TEXT NOT NULL,
    actualizado_en TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO telegram_config (clave, valor)
VALUES
    ('activo', 'true'),
    ('anticipacion_60_min', '60'),
    ('anticipacion_30_min', '30'),
    ('zona_horaria', 'America/Bogota')
ON CONFLICT (clave) DO NOTHING;
    """)


def downgrade() -> None:
    op.execute("""
DROP TABLE IF EXISTS telegram_notificaciones_pendientes;
DROP TABLE IF EXISTS telegram_integraciones;
DROP TABLE IF EXISTS telegram_config;
    """)
