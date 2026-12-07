"""Servicio de notificaciones por Telegram (Telegram Bot API).

Usa httpx (ya dependencia del proyecto) para llamar a la API de Telegram.
No almacena el token del bot en código: se lee de variable de entorno
TELEGRAM_BOT_TOKEN. Toda entrega queda registrada para auditoría y reintento.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

import httpx
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.notificaciones.models import (
    TelegramIntegracion,
    TelegramNotificacionPendiente,
    TelegramConfig,
)

logger = logging.getLogger("notificaciones.telegram")
MAX_INTENTOS = 3

TELEGRAM_API_BASE = "https://api.telegram.org/bot{token}"
TELEGRAM_SEND_MESSAGE = "/sendMessage"

# ---------- Config helpers ----------


async def _get_config(db: AsyncSession, clave: str, default: str) -> str:
    res = await db.execute(select(TelegramConfig.valor).where(TelegramConfig.clave == clave))
    row = res.scalar_one_or_none()
    return row if row is not None else default


async def _es_activo(db: AsyncSession) -> bool:
    return (await _get_config(db, "activo", "true")) == "true"


async def _anticipacion(db: AsyncSession, clave: str, default_min: int) -> int:
    try:
        return int(await _get_config(db, clave, str(default_min)))
    except ValueError:
        return default_min


# ---------- Envío a Telegram ----------


async def enviar_mensaje_telegram(
    chat_id: int,
    texto: str,
    token_bot: str,
    timeout_s: float = 10.0,
) -> tuple[bool, Optional[str]]:
    """Envía un mensaje por Telegram Bot API.

    Devuelve (ok, error_mensaje). Nunca lanza excepción al caller.
    """
    url = TELEGRAM_API_BASE.format(token=token_bot) + TELEGRAM_SEND_MESSAGE
    payload = {"chat_id": chat_id, "text": texto, "parse_mode": "Markdown", "disable_web_page_preview": True}
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.post(url, json=payload)
        if resp.is_success:
            return True, None
        return False, f"HTTP {resp.status_code}: {resp.text[:200]}"
    except httpx.TimeoutException:
        return False, "Timeout al contactar Telegram"
    except httpx.RequestError as exc:
        return False, f"Error de red: {exc}"
    except Exception as exc:  # noqa: BLE001
        return False, f"Error inesperado: {exc}"


# ---------- Programación / cola persistente ----------


def _evento_id(tipo: str, partido_id: str | None, user_id: str, momento: str) -> str:
    """Identificador determinista para idempotencia de notificaciones."""
    import hashlib

    base = f"{tipo}|{partido_id or '-'}|{user_id}|{momento}"
    return hashlib.sha256(base.encode("utf-8")).hexdigest()[:32]


async def programar_notificacion(
    db: AsyncSession,
    *,
    user_id: str,
    chat_id: int,
    tipo: str,
    titulo: str,
    cuerpo: str,
    programado_en: datetime,
    partido_id: str | None = None,
    torneo_id: str | None = None,
    evento_id: str | None = None,
    sobreescribir_si_existe: bool = True,
) -> TelegramNotificacionPendiente | None:
    """Crea (o actualiza idempotentemente) una notificación pendiente.

    Si `evento_id` ya existe y `sobreescribir_si_existe`, actualiza título/cuerpo/programado_en
    en lugar de duplicar. Devuelve None si ya existe y no se sobreescribe.
    """
    if evento_id is None:
        momento = programado_en.isoformat()
        evento_id = _evento_id(tipo, partido_id or "", user_id, momento)

    if sobreescribir_si_existe and evento_id:
        res = await db.execute(
            select(TelegramNotificacionPendiente).where(
                TelegramNotificacionPendiente.evento_id == evento_id,
                TelegramNotificacionPendiente.enviado == False,  # noqa: E712
            )
        )
        existente = res.scalar_one_or_none()
        if existente:
            existente.titulo = titulo
            existente.cuerpo = cuerpo
            existente.programado_en = programado_en
            existente.tipo = tipo
            existente.partido_id = partido_id
            existente.torneo_id = torneo_id
            existente.chat_id = chat_id
            existente.ultimo_error = None
            existente.intentos = 0
            await db.flush()
            return existente

    pendiente = TelegramNotificacionPendiente(
        user_id=user_id,
        chat_id=chat_id,
        tipo=tipo,
        titulo=titulo,
        cuerpo=cuerpo,
        programado_en=programado_en,
        partido_id=partido_id,
        torneo_id=torneo_id,
        evento_id=evento_id,
    )
    db.add(pendiente)
    await db.flush()
    return pendiente


async def cancelar_pendientes_por_evento(
    db: AsyncSession, evento_id: str, excluir_enviados: bool = True
) -> int:
    """Marca como no-enviables (envío cancelado) las pendientes de un evento."""
    res = await db.execute(
        select(TelegramNotificacionPendiente).where(
            TelegramNotificacionPendiente.evento_id == evento_id,
            TelegramNotificacionPendiente.enviado == False,  # noqa: E712
        )
    )
    items = res.scalars().all()
    for it in items:
        it.enviado = True  # se "envía" lógicamente para que el scheduler lo ignore
        it.enviado_en = datetime.now(timezone.utc)
        it.ultimo_error = "cancelado_por_evento"
    await db.flush()
    return len(items)


# ---------- Procesamiento de la cola (scheduler) ----------


async def obtener_pendientes_para_enviar(
    db: AsyncSession, ahora: datetime, limite: int = 100
) -> list[TelegramNotificacionPendiente]:
    """Devuelve notificaciones pendientes cuya hora programada ya llegó y que aún tienen intentos."""
    res = await db.execute(
        select(TelegramNotificacionPendiente)
        .where(
            TelegramNotificacionPendiente.enviado == False,  # noqa: E712
            TelegramNotificacionPendiente.programado_en <= ahora,
            (TelegramNotificacionPendiente.ultimo_error.is_(None))
            | (TelegramNotificacionPendiente.intentos < MAX_INTENTOS),
        )
        .order_by(TelegramNotificacionPendiente.programado_en.asc())
        .limit(limite)
    )
    return list(res.scalars().all())


async def marcar_enviada(
    db: AsyncSession,
    pendiente: TelegramNotificacionPendiente,
    ok: bool,
    error: Optional[str] = None,
) -> None:
    pendiente.intentos = (pendiente.intentos or 0) + 1
    pendiente.actualizado_en = datetime.now(timezone.utc)
    pendiente.ultimo_error = error
    if ok:
        pendiente.enviado = True
        pendiente.enviado_en = datetime.now(timezone.utc)
        pendiente.ultimo_error = None
    elif pendiente.intentos >= MAX_INTENTOS:
        # Desistido tras agotar reintentos: se marca enviado para no reintentar.
        pendiente.enviado = True
        pendiente.enviado_en = datetime.now(timezone.utc)
    # Si falló y aún quedan intentos, queda enviado=False para reintentar en siguiente ciclo.
    await db.flush()


async def obtener_pendientes_fallidas(db: AsyncSession, limite: int = 50) -> list[TelegramNotificacionPendiente]:
    """Notificaciones que fallaron pero aún tienen intentos de reintento pendientes."""
    res = await db.execute(
        select(TelegramNotificacionPendiente)
        .where(
            TelegramNotificacionPendiente.enviado == False,  # noqa: E712
            TelegramNotificacionPendiente.ultimo_error.is_not(None),
            TelegramNotificacionPendiente.intentos < MAX_INTENTOS,
        )
        .order_by(TelegramNotificacionPendiente.programado_en.asc())
        .limit(limite)
    )
    return list(res.scalars().all())


# ==================== Programación de avisos por partido ====================

async def programar_avisos_para_partido(db: AsyncSession, partido_id: str) -> int:
    """Crea avisos de 60 y 30 min para los atletas de ambos equipos de un partido.

    Devuelve la cantidad de notificaciones programadas. Es idempotente por evento:
    volver a llamar no duplica avisos para el mismo partido y momento.
    """
    from datetime import timedelta

    from app.partidos.models import Partido
    from app.torneos.models import Categoria, Rama, Torneo
    from app.equipos.models import Equipo
    from app.atletas.models import Atleta

    # Carga del partido con contexto de torneo/categoria/equipos.
    res = await db.execute(select(Partido).where(Partido.id == partido_id))  # type: ignore[name-defined]
    partido = res.scalar_one_or_none()
    if not partido or not partido.fecha_hora:
        return 0
    if partido.estado in {"finalizado", "cancelado"}:
        return 0

    # Contexto de torneo y categoría.
    res_cat = await db.execute(select(Categoria).where(Categoria.id == partido.categoria_id))  # type: ignore[name-defined]
    cat = res_cat.scalar_one_or_none()
    torneo_id = None
    torneo_nombre = "Torneo"
    if cat:
        res_rama = await db.execute(select(Rama).where(Rama.id == cat.rama_id))  # type: ignore[name-defined]
        rama = res_rama.scalar_one_or_none()
        if rama:
            res_t = await db.execute(select(Torneo).where(Torneo.id == rama.torneo_id))  # type: ignore[name-defined]
            torneo = res_t.scalar_one_or_none()
            if torneo:
                torneo_id = str(torneo.id)
                torneo_nombre = torneo.nombre

    # Equipos y atletas con cuenta de usuario.
    equipo_ids = [e for e in (partido.equipo_local_id, partido.equipo_visit_id) if e]
    if not equipo_ids:
        return 0

    res_atletas = await db.execute(select(Atleta).where(Atleta.equipo_id.in_(equipo_ids), Atleta.user_id.is_not(None)))  # type: ignore[name-defined]
    atletas = list(res_atletas.scalars().all())

    user_ids = [str(a.user_id) for a in atletas if a.user_id]
    if not user_ids:
        return 0

    # Integraciones activas.
    res_integ = await db.execute(select(TelegramIntegracion).where(
        TelegramIntegracion.user_id.in_(user_ids),
        TelegramIntegracion.notificaciones_activas == True,  # noqa: E712
        TelegramIntegracion.chat_id.is_not(None),
    ))
    integraciones = {str(i.user_id): i for i in res_integ.scalars().all()}

    fecha_hora = partido.fecha_hora
    if fecha_hora.tzinfo is None:
        from zoneinfo import ZoneInfo
        fecha_hora = fecha_hora.replace(tzinfo=ZoneInfo("America/Bogota"))

    anticip_60 = await _anticipacion(db, "anticipacion_60_min", 60)
    anticip_30 = await _anticipacion(db, "anticipacion_30_min", 30)

    # Nombres de equipos.
    res_eq = await db.execute(select(Equipo).where(Equipo.id.in_(equipo_ids)))  # type: ignore[name-defined]
    equipos = {str(e.id): e.nombre for e in res_eq.scalars().all()}

    categoria_nombre = cat.nombre if cat else "Categoría"
    fase = partido.fase or "grupos"

    programadas = 0
    for user_id in user_ids:
        integ = integraciones.get(user_id)
        if not integ:
            continue
        chat_id = integ.chat_id

        # Equipo del atleta y rival.
        equipo_nombre = None
        rival_nombre = "Rival"
        for a in atletas:
            if str(a.user_id) == user_id:
                equipo_nombre = equipos.get(str(a.equipo_id), "Equipo")
                break
        if equipo_nombre:
            for eid, nom in equipos.items():
                if nom != equipo_nombre:
                    rival_nombre = nom
                    break

        cuerpo = _mensaje_partido(
            torneo_nombre, str(partido.id), categoria_nombre, fase,
            equipo_nombre or "Equipo", rival_nombre,
            partido.cancha or "Por definir", fecha_hora,
        )

        for minutos, tipo in ((anticip_60, "aviso_60min"), (anticip_30, "aviso_30min")):
            programado_en = fecha_hora - timedelta(minutes=minutos)
            if programado_en <= datetime.now(timezone.utc):
                continue  # ya pasó la ventana de aviso
            await programar_notificacion(
                db=db, user_id=user_id, chat_id=chat_id, tipo=tipo,
                titulo=f"🏐 Partido en {minutos} minutos",
                cuerpo=cuerpo, programado_en=programado_en,
                partido_id=partido_id, torneo_id=torneo_id,
                evento_id=f"partido:{partido_id}|user:{user_id}|{tipo}|{int(programado_en.timestamp())}",
            )
            programadas += 1

    await db.flush()
    return programadas


def _mensaje_partido(
    torneo: str, partido_id: str, categoria: str, fase: str,
    equipo: str, rival: str, cancha: str, fecha_hora,
) -> str:
    """Construye el mensaje de notificación de partido (Markdown)."""
    tz = ZoneInfo_tz()
    hora_local = fecha_hora.astimezone(tz) if hasattr(fecha_hora, "astimezone") else fecha_hora.replace(tzinfo=tz)
    fecha_str = hora_local.strftime("%d/%m/%Y")
    hora_str = hora_local.strftime("%I:%M %p").replace("AM", "a. m.").replace("PM", "p. m.")
    return (
        f"🏐 *PRÓXIMO PARTIDO*\n"
        f"Torneo: {torneo}\n"
        f"Partido: #{partido_id}\n"
        f"Categoría: {categoria} ({fase})\n"
        f"Equipo: {equipo}\n"
        f"Rival: {rival}\n\n"
        f"📍 Cancha: {cancha}\n"
        f"🕒 Hora estimada: {hora_str} ({fecha_str})\n\n"
        f"⏰ Prepárate para tu encuentro.\n"
        f"Recuerda que los horarios pueden presentar modificaciones durante el desarrollo del torneo."
    )


def ZoneInfo_tz():
    from zoneinfo import ZoneInfo
    return ZoneInfo("America/Bogota")


async def cancelar_avisos_partido(db: AsyncSession, partido_id: str) -> int:
    """Cancela (marca como procesadas sin enviar) los avisos pendientes de un partido."""
    res = await db.execute(
        select(TelegramNotificacionPendiente).where(
            TelegramNotificacionPendiente.partido_id == partido_id,
            TelegramNotificacionPendiente.enviado == False,  # noqa: E712
        )
    )
    items = list(res.scalars().all())
    ahora = datetime.now(timezone.utc)
    for it in items:
        it.enviado = True
        it.enviado_en = ahora
        it.ultimo_error = "cancelado_por_programacion"
    await db.flush()
    return len(items)


async def obtener_chat_por_token(token_bot: str, token_vinculacion: str) -> dict | None:
    """Busca en las actualizaciones del bot el chat que envió el token de vinculación.

    Devuelve {chat_id, username, nombre} o None. No consume las actualizaciones
    (sin offset), así que reintentar es seguro.
    """
    url = TELEGRAM_API_BASE.format(token=token_bot) + "/getUpdates"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url)
        if not resp.is_success:
            return None
        for upd in resp.json().get("result", []):
            msg = upd.get("message") or upd.get("edited_message") or {}
            texto = (msg.get("text") or "").strip()
            chat = msg.get("chat") or {}
            if not texto or not chat.get("id"):
                continue
            if texto == token_vinculacion or texto == f"/start {token_vinculacion}":
                return {
                    "chat_id": chat["id"],
                    "username": chat.get("username"),
                    "nombre": chat.get("first_name") or chat.get("title"),
                }
    except Exception:  # noqa: BLE001 - Telegram caído no debe romper la vinculación
        return None
    return None

