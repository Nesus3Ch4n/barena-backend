from pydantic import BaseModel, Field, field_validator
from typing import List, Optional, Any, Literal
from datetime import date, datetime

class CategoriaIn(BaseModel):
    nombre: str = Field(min_length=1, max_length=50)
    formato: str = Field(default="grupos", pattern="^(grupos|eliminatoria|round_robin|custom)$")
    cuadro_perdedores: bool = False
    equipos_x_grupo: int = Field(default=4, ge=2, le=8)
    sets_x_partido: int = Field(default=3)
    puntos_x_set: int = Field(default=21)
    avance_x_grupo: int = Field(default=2, ge=1, le=4)
    clasificacion: str = Field(default="grupos", pattern="^(grupos|ranking_general)$")
    criterio_clasif: str = Field(default="PG>CP", max_length=200)
    ranking_general_enabled: bool = True
    bracket_tipo: str = Field(default="general", pattern="^(general|diamante|oro|diamante_oro)$")
    diferencia_dos_puntos: bool = True

    @field_validator("sets_x_partido")
    @classmethod
    def check_sets(cls, v):
        if v not in (1, 2, 3, 5):
            raise ValueError("sets_x_partido debe ser 1, 2, 3 o 5")
        return v

    @field_validator("puntos_x_set")
    @classmethod
    def check_puntos(cls, v):
        if v not in (15, 21, 25):
            raise ValueError("puntos_x_set debe ser 15, 21 o 25")
        return v

    @field_validator("criterio_clasif")
    @classmethod
    def check_criterio(cls, v):
        # permite 1-16 criterios separados por >  (ej: PTS>SF>CP>JL)
        if v is None:
            return v
        parts = [p.strip() for p in v.split(">") if p.strip()]
        if len(parts) < 1 or len(parts) > 16:
            raise ValueError("criterio_clasif debe tener 1-16 criterios separados por >")
        valid = {"PG","PE","PP","PJ","PTS","SF","SC","PF","PC","DP","DS","CP","CS","JL","V","S","P","SG","PPG"}
        # mapea V->PG, S->SF, P->PF para compatibilidad
        for p in parts:
            if p not in valid and p.upper() not in valid:
                # permitir tambien formas antiguas V,S,P
                if p not in {"V","S","P","DP","SG"}:
                    raise ValueError(f"criterio desconocido: {p}")
        return v

    class Config:
        extra = "forbid"

class RamaIn(BaseModel):
    tipo: str = Field(pattern="^(masc|fem|mixto)$")
    nombre_custom: Optional[str] = None
    activa: bool = True
    categorias: List[CategoriaIn] = Field(default_factory=list)

class TorneoCreate(BaseModel):
    nombre: str = Field(min_length=2, max_length=120)
    deporte_id: Optional[str] = None
    deporte_nombre: Optional[str] = "volei_playa"
    fecha_inicio: Optional[datetime] = None
    fecha_fin: Optional[datetime] = None
    sede: Optional[str] = None
    ciudad: Optional[str] = None
    publico: bool = False
    ramas: List[RamaIn] = Field(default_factory=list)

    @field_validator("deporte_nombre")
    @classmethod
    def normalize_deporte(cls, v):
        return v.lower().strip() if v else v

class JuezVincularIn(BaseModel):
    email: str = Field(min_length=5, max_length=255)
    rol: Optional[str] = Field(default=None, max_length=24)

class JuezRolIn(BaseModel):
    # Asigna el rol de oficial al juez vinculado (None = quitar el rol, queda vinculado legacy)
    rol: Optional[str] = Field(default=None, max_length=24)

class ComunicarIn(BaseModel):
    destino: str = Field(default="atletas", pattern="^(atletas|jueces|todos)$")
    titulo: str = Field(min_length=2, max_length=120)
    mensaje: str = Field(default="", max_length=2000)
    idempotencia_key: Optional[str] = Field(default=None, max_length=120)

class PuntosClasificacionIn(BaseModel):
    ganado: int = Field(default=3, ge=0, le=100)
    empatado: int = Field(default=2, ge=0, le=100)
    perdido: int = Field(default=1, ge=0, le=100)


class ClasificacionIn(BaseModel):
    criterios: List[Literal["puntos", "sets", "puntos_partido"]] = Field(min_length=1, max_length=3)
    puntos: PuntosClasificacionIn = Field(default_factory=PuntosClasificacionIn)


class PuntosClasificacionIn(BaseModel):
    ganado: int = Field(default=3, ge=0, le=100)
    empatado: int = Field(default=2, ge=0, le=100)
    perdido: int = Field(default=1, ge=0, le=100)


class ClasificacionIn(BaseModel):
    criterios: List[Literal["puntos", "sets", "puntos_partido"]] = Field(min_length=1, max_length=3)
    puntos: PuntosClasificacionIn = Field(default_factory=PuntosClasificacionIn)


class VisibilidadUpdate(BaseModel):
    fixture_visible: Optional[bool] = None
    grupos_visible: Optional[bool] = None
    posiciones_visible: Optional[bool] = None
    stats_visible: Optional[bool] = None
    ranking_visible: Optional[bool] = None
    publico: Optional[bool] = None
    imagen_url: Optional[str] = Field(default=None, max_length=500)

class TorneoUpdate(BaseModel):
    nombre: Optional[str] = Field(default=None, min_length=2, max_length=120)
    sede: Optional[str] = Field(default=None, max_length=120)
    ciudad: Optional[str] = Field(default=None, max_length=120)
    fecha_inicio: Optional[datetime] = None
    fecha_fin: Optional[datetime] = None
    publico: Optional[bool] = None
    estado: Optional[str] = Field(default=None, pattern="^(borrador|activo|en_curso|finalizado)$")
    deporte_nombre: Optional[str] = Field(default=None, max_length=50)

class RamaUpdate(BaseModel):
    tipo: Optional[str] = Field(default=None, pattern="^(masc|fem|mixto)$")
    nombre_custom: Optional[str] = Field(default=None, max_length=50)
    activa: Optional[bool] = None

class CategoriaUpdate(BaseModel):
    nombre: Optional[str] = Field(default=None, min_length=1, max_length=50)
    formato: Optional[str] = Field(default=None, pattern="^(grupos|eliminatoria|round_robin|custom)$")
    cuadro_perdedores: Optional[bool] = None
    equipos_x_grupo: Optional[int] = Field(default=None, ge=2, le=8)
    sets_x_partido: Optional[int] = None
    puntos_x_set: Optional[int] = None
    avance_x_grupo: Optional[int] = Field(default=None, ge=1, le=4)
    clasificados: Optional[int] = Field(default=None, ge=1, le=64)
    criterio_emparejamiento: Optional[str] = Field(default=None, pattern="^(directo|ladder)$")
    reglas_partido: Optional[dict] = None
    clasificacion: Optional[str] = Field(default=None, pattern="^(grupos|ranking_general)$")
    criterio_clasif: Optional[str] = None
    ranking_general_enabled: Optional[bool] = None
    bracket_tipo: Optional[str] = Field(default=None, pattern="^(general|diamante|oro|diamante_oro)$")
    diferencia_dos_puntos: Optional[bool] = None

    @field_validator("sets_x_partido")
    @classmethod
    def check_sets_upd(cls, v):
        if v is None:
            return v
        if v not in (1, 2, 3, 5):
            raise ValueError("sets_x_partido debe ser 1, 2, 3 o 5")
        return v

    @field_validator("puntos_x_set")
    @classmethod
    def check_puntos_upd(cls, v):
        if v is None:
            return v
        if v not in (15, 21, 25):
            raise ValueError("puntos_x_set debe ser 15, 21 o 25")
        return v

    @field_validator("criterio_clasif")
    @classmethod
    def check_criterio_upd(cls, v):
        if v is None:
            return v
        parts = [p.strip() for p in v.split(">") if p.strip()]
        if len(parts) < 1 or len(parts) > 16:
            raise ValueError("criterio_clasif debe tener 1-16 criterios")
        valid = {"PG","PE","PP","PJ","PTS","SF","SC","PF","PC","DP","DS","CP","CS","JL","V","S","P","SG","PPG"}
        for p in parts:
            if p not in valid and p.upper() not in valid and p not in {"V","S","P","DP","SG"}:
                raise ValueError(f"criterio desconocido: {p}")
        return v

class TorneoOut(BaseModel):
    id: str
    nombre: str
    slug: str
    deporte_id: str
    organizador_id: str
    fecha_inicio: Optional[datetime]
    fecha_fin: Optional[datetime]
    sede: Optional[str]
    ciudad: Optional[str]
    estado: str
    publico: bool
    config_visibilidad: Any

class RamaOut(BaseModel):
    id: str
    torneo_id: str
    tipo: str
    nombre_custom: Optional[str]
    activa: bool

class CategoriaOut(BaseModel):
    id: str
    rama_id: str
    nombre: str
    formato: str
    cuadro_perdedores: bool
    equipos_x_grupo: int
    sets_x_partido: int
    puntos_x_set: int
    avance_x_grupo: int
    clasificacion: str
    ranking_general_enabled: bool
    bracket_tipo: str
    diferencia_dos_puntos: bool
