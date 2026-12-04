"""cola de salida de WhatsApp (modo borrador)

Revision ID: 019_whatsapp_outbox
Revises: 018_notificaciones_eventos
Create Date: 2026-12-04

Aditiva e idempotente. No elimina datos. Los mensajes quedan en estado
'borrador' hasta que se configure un proveedor y se implemente su envio.
"""
from alembic import op

revision = "019_whatsapp_outbox"
down_revision = "018_notificaciones_eventos"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE IF NOT EXISTS whatsapp_outbox (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        evento_id VARCHAR(120) NOT NULL,
        telefono VARCHAR(20) NOT NULL,
        tipo VARCHAR(30) NOT NULL DEFAULT 'general',
        titulo VARCHAR(120) NOT NULL,
        cuerpo TEXT,
        metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
        estado VARCHAR(20) NOT NULL DEFAULT 'borrador',
        proveedor VARCHAR(30),
        intentos INTEGER NOT NULL DEFAULT 0,
        ultimo_error TEXT,
        creado_en TIMESTAMPTZ NOT NULL DEFAULT now(),
        enviado_en TIMESTAMPTZ
    );
    """)
    op.execute("""
    CREATE UNIQUE INDEX IF NOT EXISTS ux_whatsapp_outbox_user_evento
        ON whatsapp_outbox (user_id, evento_id);
    CREATE INDEX IF NOT EXISTS ix_whatsapp_outbox_estado
        ON whatsapp_outbox (estado, creado_en DESC);
    """)
    # Sin politicas: la clave publica no lee la cola. El backend usa el rol
    # postgres, que no esta sujeto a RLS.
    op.execute("ALTER TABLE whatsapp_outbox ENABLE ROW LEVEL SECURITY;")


def downgrade() -> None:
    # No se elimina la tabla: conserva mensajes pendientes de envio.
    op.execute("ALTER TABLE whatsapp_outbox DISABLE ROW LEVEL SECURITY;")
