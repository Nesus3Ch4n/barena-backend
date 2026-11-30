import asyncio
import json

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func

from app.shared.database import get_db, AsyncSessionLocal
from app.shared.security import get_current_user
from app.shared.errors import NotFound
from app.notificaciones.models import Notificacion

router = APIRouter(prefix="/notificaciones", tags=["notificaciones"])


def _out(n: Notificacion) -> dict:
    # Las claves originales se conservan; las demás son aditivas.
    return {
        "id": n.id, "tipo": n.tipo, "titulo": n.titulo, "cuerpo": n.cuerpo,
        "partido_id": n.partido_id, "leida": n.leida,
        "creada_en": n.creada_en.isoformat() if n.creada_en else None,
        "torneo_id": getattr(n, "torneo_id", None),
        "entidad_tipo": getattr(n, "entidad_tipo", None),
        "entidad_id": getattr(n, "entidad_id", None),
        "metadata": getattr(n, "datos", None) or {},
        "importante": bool(getattr(n, "importante", False)),
    }


@router.get("", response_model=dict)
async def mias(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(Notificacion).where(Notificacion.user_id == user.id).order_by(Notificacion.creada_en.desc()).limit(50))
    items = res.scalars().all()
    res2 = await db.execute(select(func.count()).where(Notificacion.user_id == user.id, Notificacion.leida == False))
    return {"success": True, "data": {"items": [_out(n) for n in items], "no_leidas": res2.scalar() or 0}, "error": None}


@router.get("/stream")
async def stream(request: Request, user=Depends(get_current_user)):
    """SSE con sondeo corto en servidor. El cliente usa fetch con Authorization."""

    async def generador():
        vistos = set()
        primero = True
        try:
            for _ in range(90):  # ~3 min; el cliente reconecta automáticamente
                if await request.is_disconnected():
                    break
                async with AsyncSessionLocal() as sesion:
                    res = await sesion.execute(
                        select(Notificacion).where(Notificacion.user_id == user.id)
                        .order_by(Notificacion.creada_en.desc()).limit(20)
                    )
                    items = res.scalars().all()
                if primero:
                    vistos = {n.id for n in items}
                    primero = False
                else:
                    nuevos = [n for n in items if n.id not in vistos]
                    vistos = {n.id for n in items}
                    for n in reversed(nuevos):
                        yield "event: notificacion\ndata: " + json.dumps(_out(n), ensure_ascii=False) + "\n\n"
                yield ": ping\n\n"
                await asyncio.sleep(2)
        except asyncio.CancelledError:
            return

    return StreamingResponse(
        generador(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


@router.patch("/leer-todas", response_model=dict)
async def marcar_todas(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    res = await db.execute(
        select(Notificacion).where(Notificacion.user_id == user.id, Notificacion.leida == False)
    )
    items = res.scalars().all()
    for n in items:
        n.leida = True
    await db.flush()
    return {"success": True, "data": {"actualizadas": len(items)}, "error": None}


@router.patch("/{notif_id}/leida", response_model=dict)
async def marcar_leida(notif_id: str, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(Notificacion).where(Notificacion.id == notif_id, Notificacion.user_id == user.id))
    n = res.scalar_one_or_none()
    if not n:
        raise NotFound("NOTIFICACION_NOT_FOUND", "Notificación no existe", {"id": notif_id})
    n.leida = True
    await db.flush()
    return {"success": True, "data": {"id": n.id, "leida": True}, "error": None}


async def crear_notificacion(db: AsyncSession, user_id: str, tipo: str, titulo: str, cuerpo: str = None, partido_id: str = None) -> None:
    """Compatibilidad con llamadores antiguos. Código nuevo: usar app.notificaciones.service.emitir."""
    db.add(Notificacion(user_id=user_id, tipo=tipo, titulo=titulo, cuerpo=cuerpo, partido_id=partido_id))
    await db.flush()
