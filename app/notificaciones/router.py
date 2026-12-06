import asyncio
import json

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, and_

from app.shared.database import get_db, AsyncSessionLocal
from app.shared.security import get_current_user, require_roles
from app.shared.errors import AppError, NotFound, BadRequest, Forbidden
from app.notificaciones.models import (
    Notificacion,
    TelegramIntegracion,
    TelegramNotificacionPendiente,
    TelegramConfig,
)
from app.notificaciones.schemas import (
    TelegramEstadoOut,
    TokenVinculacionOut,
    ValidarVinculacionIn,
    ConfigTelegramOut,
    ConfigTelegramIn,
    PendienteOut,
)
from app.notificaciones.telegram_service import (
    programar_notificacion,
    obtener_pendientes_para_enviar,
    marcar_enviada,
    enviar_mensaje_telegram,
    cancelar_pendientes_por_evento,
    obtener_pendientes_fallidas,
    _es_activo,
    _anticipacion,
)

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


# ==================== Telegram: vinculación de cuenta ====================

import os
import secrets
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

TZ_BO = ZoneInfo("America/Bogota")
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
BOT_USERNAME = os.getenv("TELEGRAM_BOT_USERNAME", "bartrack_bot")


def _token_valido() -> bool:
    return bool(BOT_TOKEN and len(BOT_TOKEN) > 0)


@router.get("/telegram/estado", response_model=dict)
async def telegram_estado(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(TelegramIntegracion).where(TelegramIntegracion.user_id == user.id))
    integ = res.scalar_one_or_none()
    if not integ:
        return {"success": True, "data": {"vinculado": False}, "error": None}
    return {"success": True, "data": TelegramEstadoOut(
        vinculado=True,
        chat_id=integ.chat_id,
        username_telegram=integ.username_telegram,
        nombre_telegram=integ.nombre_telegram,
        notificaciones_activas=integ.notificaciones_activas,
    ).model_dump(), "error": None}


@router.post("/telegram/vincular", response_model=dict)
async def telegram_vincular(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Genera un token temporal de un solo uso para vincular el chat de Telegram."""
    if not _token_valido():
        raise AppError(503, "TELEGRAM_NO_CONFIGURADO", "El bot de Telegram no está configurado en el servidor")
    token = secrets.token_urlsafe(24)
    expira_en = datetime.now(timezone.utc) + timedelta(minutes=10)

    res = await db.execute(select(TelegramIntegracion).where(TelegramIntegracion.user_id == user.id))
    integ = res.scalar_one_or_none()
    if integ:
        integ.token_vinculacion = token
        integ.token_expira_en = expira_en
        integ.token_usado = False
        await db.flush()
    else:
        integ = TelegramIntegracion(
            user_id=user.id,
            chat_id=0,
            token_vinculacion=token,
            token_expira_en=expira_en,
            token_usado=False,
            notificaciones_activas=True,
        )
        db.add(integ)
        await db.flush()

    enlace = f"https://t.me/{BOT_USERNAME}?start={token}"
    return {"success": True, "data": TokenVinculacionOut(
        token=token,
        expira_en=expira_en.isoformat(),
        enlace_bot=enlace,
    ).model_dump(), "error": None}


@router.post("/telegram/validar", response_model=dict)
async def telegram_validar(body: ValidarVinculacionIn, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Valida el token de un solo uso y vincula el chat_id del usuario."""
    res = await db.execute(select(TelegramIntegracion).where(
        TelegramIntegracion.user_id == user.id,
        TelegramIntegracion.token_vinculacion == body.token,
        TelegramIntegracion.token_usado == False,  # noqa: E712
    ))
    integ = res.scalar_one_or_none()
    if not integ:
        raise BadRequest("TOKEN_INVALIDO_O_EXPIRADO", "El token es inválido, ya fue usado o expiró")
    if integ.token_expira_en and integ.token_expira_en < datetime.now(timezone.utc):
        raise BadRequest("TOKEN_EXPIRADO", "El token de vinculación expiró")
    integ.chat_id = body.chat_id
    integ.token_usado = True
    integ.token_expira_en = None
    integ.vinculado_en = datetime.now(timezone.utc)
    await db.flush()
    return {"success": True, "data": {"vinculado": True, "chat_id": body.chat_id}, "error": None}


@router.post("/telegram/desvincular", response_model=dict)
async def telegram_desvincular(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(TelegramIntegracion).where(TelegramIntegracion.user_id == user.id))
    integ = res.scalar_one_or_none()
    if not integ:
        raise NotFound("TELEGRAM_NO_VINCULADO", "No tienes Telegram vinculado", {"user_id": user.id})
    integ.notificaciones_activas = False
    integ.chat_id = 0
    await db.flush()
    return {"success": True, "data": {"desvinculado": True}, "error": None}


# ==================== Telegram: configuración y supervisión (admin) ====================

def _cfg_out(valores: dict) -> ConfigTelegramOut:
    return ConfigTelegramOut(
        activo=valores.get("activo", "true") == "true",
        anticipacion_60_min=int(valores.get("anticipacion_60_min", "60")),
        anticipacion_30_min=int(valores.get("anticipacion_30_min", "30")),
        zona_horaria=valores.get("zona_horaria", "America/Bogota"),
    )


@router.get("/admin/telegram/config", response_model=dict, dependencies=[Depends(require_roles("organizador", "super_admin"))])
async def admin_config(db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(TelegramConfig.clave, TelegramConfig.valor))
    valores = {k: v for k, v in res.all()}
    return {"success": True, "data": _cfg_out(valores).model_dump(), "error": None}


@router.patch("/admin/telegram/config", response_model=dict, dependencies=[Depends(require_roles("organizador", "super_admin"))])
async def admin_config_patch(body: ConfigTelegramIn, db: AsyncSession = Depends(get_db)):
    cambios = {}
    if body.activo is not None:
        cambios["activo"] = "true" if body.activo else "false"
    if body.anticipacion_60_min is not None:
        cambios["anticipacion_60_min"] = str(body.anticipacion_60_min)
    if body.anticipacion_30_min is not None:
        cambios["anticipacion_30_min"] = str(body.anticipacion_30_min)
    if body.zona_horaria is not None:
        cambios["zona_horaria"] = body.zona_horaria
    for clave, valor in cambios.items():
        res = await db.execute(select(TelegramConfig).where(TelegramConfig.clave == clave))
        cfg = res.scalar_one_or_none()
        if cfg:
            cfg.valor = valor
            cfg.actualizado_en = datetime.now(timezone.utc)
        else:
            db.add(TelegramConfig(clave=clave, valor=valor))
    await db.flush()
    res = await db.execute(select(TelegramConfig.clave, TelegramConfig.valor))
    valores = {k: v for k, v in res.all()}
    return {"success": True, "data": _cfg_out(valores).model_dump(), "error": None}


@router.get("/admin/telegram/pendientes", response_model=dict, dependencies=[Depends(require_roles("organizador", "super_admin"))])
async def admin_pendientes(db: AsyncSession = Depends(get_db), limite: int = 100):
    res = await db.execute(
        select(TelegramNotificacionPendiente)
        .order_by(TelegramNotificacionPendiente.programado_en.desc())
        .limit(limite)
    )
    items = []
    for p in res.scalars().all():
        items.append(PendienteOut(
            id=p.id, user_id=p.user_id, tipo=p.tipo, titulo=p.titulo,
            programado_en=p.programado_en.isoformat() if p.programado_en else None,
            enviado=p.enviado, intentos=p.intentos, ultimo_error=p.ultimo_error,
            creado_en=p.creado_en.isoformat() if p.creado_en else None,
        ))
    return {"success": True, "data": {"items": items}, "error": None}


@router.post("/admin/telegram/procesar", response_model=dict, dependencies=[Depends(require_roles("organizador", "super_admin"))])
async def admin_procesar(request: Request, db: AsyncSession = Depends(get_db)):
    """Procesa (envía) las notificaciones pendientes cuya hora ya llegó.
    Está pensado para ser invocado por un cron (Vercel Cron o similar) periódicamente.
    """
    if not await _es_activo(db):
        return {"success": True, "data": {"procesadas": 0, "mensaje": "Notificaciones desactivadas"}, "error": None}
    if not _token_valido():
        return {"success": True, "data": {"procesadas": 0, "mensaje": "Bot de Telegram no configurado"}, "error": None}
    ahora = datetime.now(timezone.utc)
    pendientes = await obtener_pendientes_para_enviar(db, ahora, limite=200)
    procesadas = 0
    falladas = 0
    for p in pendientes:
        if not p.chat_id:
            res = await db.execute(select(TelegramIntegracion.chat_id, TelegramIntegracion.notificaciones_activas).where(TelegramIntegracion.user_id == p.user_id))
            row = res.scalar_one_or_none()
            if not row or not row[1]:
                await marcar_enviada(db, p, True)  # se omite sin error si no hay chat activo
                continue
            chat_id = row[0]
        else:
            chat_id = p.chat_id
        ok, error = await enviar_mensaje_telegram(chat_id, p.cuerpo, BOT_TOKEN)
        await marcar_enviada(db, p, ok, error)
        if ok:
            procesadas += 1
        else:
            falladas += 1
    return {"success": True, "data": {"procesadas": procesadas, "falladas": falladas, "ahora": ahora.isoformat()}, "error": None}


@router.post("/admin/telegram/reintentar/{pendiente_id}", response_model=dict, dependencies=[Depends(require_roles("organizador", "super_admin"))])
async def admin_reintentar(pendiente_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(TelegramNotificacionPendiente).where(TelegramNotificacionPendiente.id == pendiente_id))
    p = res.scalar_one_or_none()
    if not p:
        raise NotFound("PENDIENTE_NO_ENCONTRADA", "Notificación pendiente no existe", {"id": pendiente_id})
    p.enviado = False
    p.intentos = 0
    p.ultimo_error = None
    await db.flush()
    return {"success": True, "data": {"reintento_programado": True, "id": pendiente_id}, "error": None}


# ==================== Helpers internos (usados por partidos/torneos) ====================

async def _obtener_chat_activo(db: AsyncSession, user_id: str):
    res = await db.execute(select(TelegramIntegracion).where(TelegramIntegracion.user_id == user_id))
    return res.scalar_one_or_none()

router._obtener_chat_activo = _obtener_chat_activo  # expuesto para otros módulos

async def notificar_partido(
    db: AsyncSession,
    *,
    user_id: str,
    partido_id: str,
    torneo_id: str | None,
    tipo: str,
    titulo: str,
    cuerpo: str,
    programado_en: datetime,
    chat_id_override: int | None = None,
):
    """Crea una notificación pendiente para el usuario si tiene Telegram vinculado y activo."""
    if not await _es_activo(db):
        return None
    integ = await _obtener_chat_activo(db, user_id)
    if not integ or not integ.notificaciones_activas or not integ.chat_id:
        return None
    chat_id = chat_id_override or integ.chat_id
    evento_id = f"{tipo}|{partido_id}|{user_id}|{programado_en.isoformat()}"
    return await programar_notificacion(
        db=db, user_id=user_id, chat_id=chat_id, tipo=tipo, titulo=titulo,
        cuerpo=cuerpo, programado_en=programado_en, partido_id=partido_id,
        torneo_id=torneo_id, evento_id=evento_id,
    )
