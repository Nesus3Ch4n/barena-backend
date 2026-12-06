import uuid
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy import String, Integer, ForeignKey, DateTime, Text, func
from sqlalchemy.orm import Mapped, mapped_column
from app.shared.database import Base

class RankingGrupo(Base):
    __tablename__ = "rankings_grupo"
    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=uuid.uuid4)
    grupo_id: Mapped[str] = mapped_column(UUID(as_uuid=False), ForeignKey("grupos.id", ondelete="CASCADE"), nullable=False)
    equipo_id: Mapped[str] = mapped_column(UUID(as_uuid=False), ForeignKey("equipos.id", ondelete="CASCADE"), nullable=False)
    pj: Mapped[int] = mapped_column(Integer, default=0)
    pg: Mapped[int] = mapped_column(Integer, default=0)
    pe: Mapped[int] = mapped_column(Integer, default=0)
    pp: Mapped[int] = mapped_column(Integer, default=0)
    pts: Mapped[int] = mapped_column(Integer, default=0)
    sets_favor: Mapped[int] = mapped_column(Integer, default=0)
    sets_contra: Mapped[int] = mapped_column(Integer, default=0)
    puntos_favor: Mapped[int] = mapped_column(Integer, default=0)
    puntos_contra: Mapped[int] = mapped_column(Integer, default=0)
    sanciones: Mapped[int] = mapped_column(Integer, default=0)
    posicion: Mapped[int] = mapped_column(Integer, default=0)

class RankingGeneral(Base):
    __tablename__ = "rankings_general"
    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=uuid.uuid4)
    categoria_id: Mapped[str] = mapped_column(UUID(as_uuid=False), ForeignKey("categorias.id", ondelete="CASCADE"), nullable=False)
    equipo_id: Mapped[str] = mapped_column(UUID(as_uuid=False), ForeignKey("equipos.id", ondelete="CASCADE"), nullable=False)
    pj: Mapped[int] = mapped_column(Integer, default=0)
    pg: Mapped[int] = mapped_column(Integer, default=0)
    pe: Mapped[int] = mapped_column(Integer, default=0)
    pp: Mapped[int] = mapped_column(Integer, default=0)
    pts: Mapped[int] = mapped_column(Integer, default=0)
    sets_favor: Mapped[int] = mapped_column(Integer, default=0)
    sets_contra: Mapped[int] = mapped_column(Integer, default=0)
    puntos_favor: Mapped[int] = mapped_column(Integer, default=0)
    puntos_contra: Mapped[int] = mapped_column(Integer, default=0)
    sanciones: Mapped[int] = mapped_column(Integer, default=0)
    posicion: Mapped[int] = mapped_column(Integer, default=0)


class ClasificacionHistorial(Base):
    """Posición final de cada atleta en un torneo (migración 019).

    Escrita solo desde `app.rankings.service.registrar_historial_clasificacion`.
    """
    __tablename__ = "clasificacion_historial"
    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=uuid.uuid4)
    torneo_id: Mapped[str] = mapped_column(UUID(as_uuid=False), ForeignKey("torneos.id", ondelete="RESTRICT"), nullable=False)
    categoria_id: Mapped[str] = mapped_column(UUID(as_uuid=False), ForeignKey("categorias.id", ondelete="CASCADE"), nullable=False)
    equipo_id: Mapped[str] = mapped_column(UUID(as_uuid=False), ForeignKey("equipos.id", ondelete="RESTRICT"), nullable=False)
    atleta_id: Mapped[str] = mapped_column(UUID(as_uuid=False), ForeignKey("atletas.id", ondelete="CASCADE"), nullable=False)
    posicion: Mapped[int] = mapped_column(Integer, nullable=False)
    criterio: Mapped[str] = mapped_column(Text, nullable=True)
    registrado_en: Mapped[str] = mapped_column(DateTime(timezone=True), server_default=func.now())
