import uuid
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy import String, Boolean, ForeignKey, DateTime, func, Text
from sqlalchemy.orm import Mapped, mapped_column
from app.shared.database import Base


class Notificacion(Base):
    __tablename__ = "notificaciones"
    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[str] = mapped_column(UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    tipo: Mapped[str] = mapped_column(String(30), default="general", nullable=False)
    titulo: Mapped[str] = mapped_column(String(120), nullable=False)
    cuerpo: Mapped[str] = mapped_column(Text, nullable=True)
    partido_id: Mapped[str] = mapped_column(UUID(as_uuid=False), ForeignKey("partidos.id", ondelete="CASCADE"), nullable=True)
    leida: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    creada_en = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Campos aditivos (migración 018)
    torneo_id: Mapped[str] = mapped_column(UUID(as_uuid=False), nullable=True, index=True)
    evento_id: Mapped[str] = mapped_column(String(120), nullable=True, index=True)
    entidad_tipo: Mapped[str] = mapped_column(String(30), nullable=True)
    entidad_id: Mapped[str] = mapped_column(String(120), nullable=True)
    datos: Mapped[dict] = mapped_column("metadata", JSONB, default=dict, nullable=False)
    importante: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
