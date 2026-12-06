"""columna rol en torneo_jueces para los 8 oficiales del torneo

Revision ID: 015_oficiales_rol
Revises: 014_reglas
Create Date: 2026-09-28
"""
from alembic import op

revision = "015_oficiales_rol"
down_revision = "014_reglas"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
-- La tabla nunca se creó en 001; crearla aquí hace que la cadena funcione en BD vacías.
CREATE TABLE IF NOT EXISTS torneo_jueces (
    torneo_id UUID NOT NULL REFERENCES torneos(id) ON DELETE CASCADE,
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    rol VARCHAR(24),
    creado_en TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (torneo_id, user_id)
);
ALTER TABLE torneo_jueces ADD COLUMN IF NOT EXISTS rol VARCHAR(24);
CREATE UNIQUE INDEX IF NOT EXISTS uq_torneo_jueces_rol ON torneo_jueces (torneo_id, rol) WHERE rol IS NOT NULL;
    """)


def downgrade() -> None:
    op.execute("""
-- downgrade
DROP INDEX IF EXISTS uq_torneo_jueces_rol;
ALTER TABLE torneo_jueces DROP COLUMN IF EXISTS rol;
    """)
