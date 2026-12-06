"""merge de heads y alineación de notificaciones con el ORM

Revision ID: 018_p0_fixes
Revises: 008_bracket_enlaces, 017_observaciones
Create Date: 2026-11-30
"""
from alembic import op

revision = "018_p0_fixes"
down_revision = ("008_bracket_enlaces", "017_observaciones")
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Fusiona las dos ramas (008_bracket_enlaces y 017_observaciones) y
    # añade las columnas que el ORM/frontend usan, sin borrar las antiguas.
    op.execute("""
ALTER TABLE notificaciones ADD COLUMN IF NOT EXISTS user_id UUID REFERENCES users(id) ON DELETE CASCADE;
ALTER TABLE notificaciones ADD COLUMN IF NOT EXISTS cuerpo VARCHAR(2000);
ALTER TABLE notificaciones ADD COLUMN IF NOT EXISTS partido_id UUID REFERENCES partidos(id) ON DELETE CASCADE;
ALTER TABLE notificaciones ADD COLUMN IF NOT EXISTS leida BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE notificaciones ADD COLUMN IF NOT EXISTS creada_en TIMESTAMPTZ NOT NULL DEFAULT now();
ALTER TABLE notificaciones ALTER COLUMN mensaje DROP NOT NULL;
ALTER TABLE notificaciones ALTER COLUMN torneo_id DROP NOT NULL;

UPDATE notificaciones n SET user_id = a.user_id
FROM atletas a WHERE a.id = n.atleta_id AND n.user_id IS NULL;
UPDATE notificaciones SET cuerpo = mensaje WHERE cuerpo IS NULL AND mensaje IS NOT NULL;

ALTER TABLE notificaciones DROP CONSTRAINT IF EXISTS notificaciones_tipo_check;
ALTER TABLE notificaciones ADD CONSTRAINT notificaciones_tipo_check
    CHECK (tipo IN ('proximo_partido','resultado','cambio_horario','general','comunicado','asignacion'));
CREATE INDEX IF NOT EXISTS idx_notis_user ON notificaciones(user_id);
    """)


def downgrade() -> None:
    op.execute("""
DROP INDEX IF EXISTS idx_notis_user;
ALTER TABLE notificaciones DROP CONSTRAINT IF EXISTS notificaciones_tipo_check;
ALTER TABLE notificaciones ADD CONSTRAINT notificaciones_tipo_check
    CHECK (tipo IN ('proximo_partido','resultado','cambio_horario','general'));
ALTER TABLE notificaciones DROP COLUMN IF EXISTS creada_en;
ALTER TABLE notificaciones DROP COLUMN IF EXISTS leida;
ALTER TABLE notificaciones DROP COLUMN IF EXISTS partido_id;
ALTER TABLE notificaciones DROP COLUMN IF EXISTS cuerpo;
ALTER TABLE notificaciones DROP COLUMN IF EXISTS user_id;
    """)
