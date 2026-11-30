"""notificaciones centralizadas: idempotencia, contexto y resultados por W

Revision ID: 018_notificaciones_eventos
Revises: 017_observaciones
Create Date: 2026-11-30

Adicional y idempotente. No elimina columnas ni datos. No ejecutar sin
comparar antes el esquema real con information_schema.
"""
from alembic import op

revision = "018_notificaciones_eventos"
down_revision = "017_observaciones"
branch_labels = None
depends_on = None

TIPOS = (
    "general", "comunicado", "inscripcion", "proximo_partido",
    "cambio_horario", "cancelado", "resultado", "walkover", "asignacion",
)


def upgrade() -> None:
    op.execute("""
    ALTER TABLE notificaciones
        ADD COLUMN IF NOT EXISTS torneo_id UUID,
        ADD COLUMN IF NOT EXISTS evento_id VARCHAR(120),
        ADD COLUMN IF NOT EXISTS entidad_tipo VARCHAR(30),
        ADD COLUMN IF NOT EXISTS entidad_id VARCHAR(120),
        ADD COLUMN IF NOT EXISTS metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
        ADD COLUMN IF NOT EXISTS importante BOOLEAN NOT NULL DEFAULT false;
    """)

    # Esquema de 001 usa mensaje/enviada/created_at; el modelo usa cuerpo/leida/creada_en.
    # Se completan las columnas que falten sin tocar las existentes.
    op.execute("""
    DO $$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                       WHERE table_name = 'notificaciones' AND column_name = 'user_id') THEN
            ALTER TABLE notificaciones ADD COLUMN user_id UUID;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                       WHERE table_name = 'notificaciones' AND column_name = 'cuerpo') THEN
            ALTER TABLE notificaciones ADD COLUMN cuerpo TEXT;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                       WHERE table_name = 'notificaciones' AND column_name = 'leida') THEN
            ALTER TABLE notificaciones ADD COLUMN leida BOOLEAN NOT NULL DEFAULT false;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                       WHERE table_name = 'notificaciones' AND column_name = 'creada_en') THEN
            ALTER TABLE notificaciones ADD COLUMN creada_en TIMESTAMPTZ NOT NULL DEFAULT now();
        END IF;
    END $$;
    """)

    # El CHECK original de 001 no contempla los tipos ya usados por la API.
    op.execute("""
    DO $$
    DECLARE c record;
    BEGIN
        FOR c IN
            SELECT conname FROM pg_constraint
            WHERE conrelid = 'notificaciones'::regclass
              AND contype = 'c'
              AND pg_get_constraintdef(oid) ILIKE '%tipo%'
        LOOP
            EXECUTE format('ALTER TABLE notificaciones DROP CONSTRAINT %I', c.conname);
        END LOOP;
    END $$;
    """)

    op.execute("""
    CREATE UNIQUE INDEX IF NOT EXISTS ux_notificaciones_user_evento
        ON notificaciones (user_id, evento_id) WHERE evento_id IS NOT NULL;
    CREATE INDEX IF NOT EXISTS ix_notificaciones_user_creada
        ON notificaciones (user_id, creada_en DESC);
    """)

    op.execute("""
    ALTER TABLE partidos
        ADD COLUMN IF NOT EXISTS resultado_tipo VARCHAR(20),
        ADD COLUMN IF NOT EXISTS walkover_equipo_id UUID REFERENCES equipos(id) ON DELETE SET NULL;
    """)

    op.execute("""
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_name = 'notificaciones' AND column_name = 'user_id') THEN
            DROP POLICY IF EXISTS p_notificaciones_owner ON notificaciones;
            CREATE POLICY p_notificaciones_owner ON notificaciones FOR ALL
                USING (user_id = current_user_id());
        END IF;
    END $$;
    """)


def downgrade() -> None:
    # No se eliminan columnas: contienen notificaciones ya entregadas.
    op.execute("DROP POLICY IF EXISTS p_notificaciones_owner ON notificaciones")
    op.execute("DROP INDEX IF EXISTS ux_notificaciones_user_evento")
    op.execute("DROP INDEX IF EXISTS ix_notificaciones_user_creada")
