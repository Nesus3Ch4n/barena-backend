import uuid
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy import String, Integer, ForeignKey, DateTime, Text, func
from sqlalchemy.orm import Mapped, mapped_column
from app.shared.database import Base


class WhatsappOutbox(Base):
    __tablename__ = "whatsapp_outbox"
    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[str] = mapped_column(UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    evento_id: Mapped[str] = mapped_column(String(120), nullable=False)
    telefono: Mapped[str] = mapped_column(String(20), nullable=False)
    tipo: Mapped[str] = mapped_column(String(30), default="general", nullable=False)
    titulo: Mapped[str] = mapped_column(String(120), nullable=False)
    cuerpo: Mapped[str] = mapped_column(Text, nullable=True)
    datos: Mapped[dict] = mapped_column("metadata", JSONB, default=dict, nullable=False)
    estado: Mapped[str] = mapped_column(String(20), default="borrador", nullable=False)
    proveedor: Mapped[str] = mapped_column(String(30), nullable=True)
    intentos: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ultimo_error: Mapped[str] = mapped_column(Text, nullable=True)
    creado_en = mapped_column(DateTime(timezone=True), server_default=func.now())
    enviado_en: Mapped[str] = mapped_column(DateTime(timezone=True), nullable=True)
