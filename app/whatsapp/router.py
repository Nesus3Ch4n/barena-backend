from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.service import get_roles_for_user
from app.shared.database import get_db
from app.shared.errors import Forbidden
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
