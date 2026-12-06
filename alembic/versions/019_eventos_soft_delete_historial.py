"""soft-delete de torneos + historial de clasificación

Revision ID: 019_eventos_soft_delete
Revises: 018_p0_fixes
Create Date: 2026-12-04

Defensiva: todo con IF NOT EXISTS / IF EXISTS porque 008_bracket_llaves no es
ancestro del head y el DDL real de producción no fue inspeccionado.
"""
from alembic import op

revision = "019_eventos_soft_delete"
down_revision = "018_p0_fixes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
ALTER TABLE torneos ADD COLUMN IF NOT EXISTS archivado_en TIMESTAMPTZ;
ALTER TABLE torneos ADD COLUMN IF NOT EXISTS archivado_por UUID REFERENCES users(id) ON DELETE SET NULL;
ALTER TABLE torneos ADD COLUMN IF NOT EXISTS estado_anterior VARCHAR(20);
CREATE INDEX IF NOT EXISTS idx_torneos_no_archivados ON torneos (creado_en DESC) WHERE archivado_en IS NULL;

CREATE TABLE IF NOT EXISTS clasificacion_historial (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    torneo_id     UUID NOT NULL REFERENCES torneos(id) ON DELETE RESTRICT,
    categoria_id  UUID NOT NULL REFERENCES categorias(id) ON DELETE CASCADE,
    equipo_id     UUID NOT NULL REFERENCES equipos(id) ON DELETE RESTRICT,
    atleta_id     UUID NOT NULL REFERENCES atletas(id) ON DELETE CASCADE,
    posicion      INTEGER NOT NULL,
    criterio      TEXT,
    registrado_en TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (torneo_id, categoria_id, atleta_id)
);
CREATE INDEX IF NOT EXISTS idx_clasif_hist_atleta
    ON clasificacion_historial (atleta_id, registrado_en DESC);
    """)


def downgrade() -> None:
    # No se revierte el historial de posiciones: es datos deportivos.
    op.execute("""
DROP INDEX IF EXISTS idx_clasif_hist_atleta;
DROP TABLE IF EXISTS clasificacion_historial;
DROP INDEX IF EXISTS idx_torneos_no_archivados;
ALTER TABLE torneos DROP COLUMN IF EXISTS estado_anterior;
ALTER TABLE torneos DROP COLUMN IF EXISTS archivado_por;
ALTER TABLE torneos DROP COLUMN IF EXISTS archivado_en;
    """)
