import uuid
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy import String, Boolean, ForeignKey, DateTime, func, Text, BigInteger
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


class TelegramIntegracion(Base):
    """Vinculación de una cuenta de usuario con su chat de Telegram."""
    __tablename__ = "telegram_integraciones"
    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[str] = mapped_column(UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True, unique=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    nombre_telegram: Mapped[str] = mapped_column(String(120), nullable=True)
    username_telegram: Mapped[str] = mapped_column(String(120), nullable=True)
    token_vinculacion: Mapped[str] = mapped_column(String(64), nullable=True, index=True, unique=True)
    token_expira_en = mapped_column(DateTime(timezone=True), nullable=True)
    token_usado: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    notificaciones_activas: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    vinculado_en = mapped_column(DateTime(timezone=True), nullable=True)
    actualizado_en = mapped_column(DateTime(timezone=True), server_default=func.now())


class TelegramNotificacionPendiente(Base):
    """Cola persistente de notificaciones por enviar a Telegram (Postgres como almacén de trabajos)."""
    __tablename__ = "telegram_notificaciones_pendientes"
    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[str] = mapped_column(UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    partido_id: Mapped[str] = mapped_column(UUID(as_uuid=False), ForeignKey("partidos.id", ondelete="SET NULL"), nullable=True)
    torneo_id: Mapped[str] = mapped_column(UUID(as_uuid=False), ForeignKey("torneos.id", ondelete="SET NULL"), nullable=True)
    tipo: Mapped[str] = mapped_column(String(30), nullable=False)
    titulo: Mapped[str] = mapped_column(String(200), nullable=False)
    cuerpo: Mapped[str] = mapped_column(Text, nullable=False)
    programado_en = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    enviado: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    enviado_en = mapped_column(DateTime(timezone=True), nullable=True)
    intentos: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    ultimo_error: Mapped[str] = mapped_column(Text, nullable=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=True)
    evento_id: Mapped[str] = mapped_column(String(64), nullable=True, index=True, unique=True)
    creado_en = mapped_column(DateTime(timezone=True), server_default=func.now())
    actualizado_en = mapped_column(DateTime(timezone=True), server_default=func.now())


class TelegramConfig(Base):
    """Configuración administrativa del sistema de notificaciones Telegram."""
    __tablename__ = "telegram_config"
    clave: Mapped[str] = mapped_column(String(80), primary_key=True)
    valor: Mapped[str] = mapped_column(Text, nullable=False)
    actualizado_en = mapped_column(DateTime(timezone=True), server_default=func.now())