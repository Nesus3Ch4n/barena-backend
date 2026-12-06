"""Schemas para notificaciones por Telegram."""
from __future__ import annotations

from pydantic import BaseModel, Field
from typing import Optional


class TelegramEstadoOut(BaseModel):
    vinculado: bool
    chat_id: Optional[int] = None
    username_telegram: Optional[str] = None
    nombre_telegram: Optional[str] = None
    notificaciones_activas: bool = False


class TokenVinculacionOut(BaseModel):
    token: str
    expira_en: str
    enlace_bot: str


class ValidarVinculacionIn(BaseModel):
    token: str = Field(min_length=6, max_length=64)
    chat_id: int


class DesvincularIn(BaseModel):
    pass


class ConfigTelegramOut(BaseModel):
    activo: bool
    anticipacion_60_min: int
    anticipacion_30_min: int
    zona_horaria: str


class ConfigTelegramIn(BaseModel):
    activo: Optional[bool] = None
    anticipacion_60_min: Optional[int] = Field(None, ge=0, le=10080)
    anticipacion_30_min: Optional[int] = Field(None, ge=0, le=10080)
    zona_horaria: Optional[str] = None


class PendienteOut(BaseModel):
    id: str
    user_id: str
    tipo: str
    titulo: str
    programado_en: Optional[str]
    enviado: bool
    intentos: int
    ultimo_error: Optional[str]
    creado_en: Optional[str]
