import hmac
import os

from fastapi import APIRouter, Depends, Header, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.service import get_roles_for_user
from app.shared.database import get_db
from app.shared.errors import AppError, Forbidden
from app.shared.security import get_current_user
from app.whatsapp import service

router = APIRouter(prefix="/whatsapp", tags=["whatsapp"])

STAFF = ("organizador", "super_admin")


@router.get("/outbox", response_model=dict)
async def outbox(
    estado: str | None = Query(default=None, max_length=20),
    limite: int = Query(default=50, ge=1, le=100),
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    roles = await get_roles_for_user(db, user.id)
    if not any(r in roles for r in STAFF):
        raise Forbidden("Solo organizadores pueden revisar la cola de WhatsApp")
    return {"success": True, "data": await service.resumen(db, estado, limite), "error": None}


@router.post("/outbox/procesar", response_model=dict)
async def procesar_outbox(
    limite: int = Query(default=10, ge=1, le=25),
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    roles = await get_roles_for_user(db, user.id)
    if not any(r in roles for r in STAFF):
        raise Forbidden("Solo organizadores pueden procesar la cola de WhatsApp")
    return {"success": True, "data": await service.procesar(limite), "error": None}


@router.post("/outbox/procesar-cron", response_model=dict)
async def procesar_cron(
    limite: int = Query(default=10, ge=1, le=25),
    x_whatsapp_secret: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    esperado = os.getenv("WHATSAPP_CRON_SECRET")
    if not esperado:
        raise AppError(503, "CRON_NO_CONFIGURADO", "Falta WHATSAPP_CRON_SECRET en el servidor")
    bearer = authorization.removeprefix("Bearer ").strip() if authorization else None
    token = x_whatsapp_secret or bearer
    if not token or not hmac.compare_digest(token, esperado):
        raise Forbidden("Secreto de cron invalido")
    return {"success": True, "data": await service.procesar(limite), "error": None}
