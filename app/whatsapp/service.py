"""Cola de salida de WhatsApp.

La notificacion in-app y el mensaje de WhatsApp nacen del mismo evento. La
cola se llena en 'borrador' y un procesador la envia por el gateway elegido.
Best-effort: nunca rompe el flujo de negocio que origino la notificacion.
"""
import logging
import os
import re
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.auth.models import Profile
from app.shared.database import AsyncSessionLocal
from app.shared.errors import AppError
from app.whatsapp import evolution
from app.whatsapp.models import WhatsappOutbox

log = logging.getLogger("servetrack.whatsapp")

_session_factory = AsyncSessionLocal

MAX_INTENTOS = 3
# Lock de sesion: un solo procesador a la vez aunque haya cron y staff.
LOCK_ID = 1464023652


def telefono_e164(valor: str | None, pais: str = "57") -> str | None:
    """Normaliza a E.164. Celular colombiano de 10 digitos recibe el pais."""
    digitos = re.sub(r"\D", "", valor or "")
    if digitos.startswith("00"):
        digitos = digitos[2:]
    if not digitos:
        return None
    if len(digitos) == 10 and pais:
        digitos = f"{pais}{digitos}"
    if 10 <= len(digitos) <= 15:
        return f"+{digitos}"
    return None


async def encolar(user_id, evento_id, tipo, titulo, cuerpo=None, *,
                  metadata=None, partido_id=None, torneo_id=None) -> bool:
    """Encola un mensaje si el perfil tiene telefono valido. Dedupe por evento."""
    if not user_id or not evento_id:
        return False
    try:
        async with _session_factory() as sesion:
            telefono = (await sesion.execute(
                select(Profile.telefono).where(Profile.id == str(user_id))
            )).scalar_one_or_none()
            destino = telefono_e164(telefono)
            if not destino:
                return False
            datos = dict(metadata or {})
            if partido_id:
                datos.setdefault("partido_id", str(partido_id))
            if torneo_id:
                datos.setdefault("torneo_id", str(torneo_id))
            # La cola queda en 'borrador' hasta que el gateway este configurado;
            # el procesador la envia y la pasa a 'enviado' o 'error'.
            resultado = await sesion.execute(
                pg_insert(WhatsappOutbox).values(
                    user_id=str(user_id),
                    evento_id=evento_id,
                    telefono=destino,
                    tipo=tipo,
                    titulo=str(titulo)[:120],
                    cuerpo=(cuerpo or "")[:4000],
                    datos=datos,
                    estado="borrador",
                    proveedor=os.getenv("WHATSAPP_PROVIDER"),
                ).on_conflict_do_nothing(index_elements=["user_id", "evento_id"])
            )
            await sesion.commit()
            return bool(resultado.rowcount)
    except Exception:
        log.warning("whatsapp no encolado user=%s evento=%s", user_id, evento_id, exc_info=True)
        return False


async def procesar(limite: int = 10, max_intentos: int = MAX_INTENTOS, *,
                   session_factory=None, enviar=None) -> dict:
    """Envia hasta `limite` mensajes pendientes, con un solo procesador a la vez."""
    if enviar is None:
        if not evolution.configurado():
            raise AppError(503, "WHATSAPP_NO_CONFIGURADO",
                           "Configura EVOLUTION_API_URL, EVOLUTION_API_KEY y EVOLUTION_INSTANCE")
        enviar = evolution.enviar_texto

    fabrica = session_factory or _session_factory
    detalle = []
    enviados = errores = 0

    async with fabrica() as sesion:
        adquirido = False
        try:
            libre = (await sesion.execute(
                select(func.pg_try_advisory_lock(LOCK_ID))
            )).scalar()
            if not libre:
                return {"procesados": 0, "enviados": 0, "errores": 0,
                        "ocupado": True, "detalle": []}
            adquirido = True

            filas = (await sesion.execute(
                select(WhatsappOutbox)
                .where(WhatsappOutbox.estado.in_(("borrador", "error")),
                       WhatsappOutbox.intentos < max_intentos)
                .order_by(WhatsappOutbox.creado_en)
                .limit(limite)
            )).scalars().all()

            for fila in filas:
                fila.intentos = (fila.intentos or 0) + 1
                fila.proveedor = "evolution"
                try:
                    await enviar(fila.telefono, _texto(fila))
                except Exception as exc:
                    fila.estado = "error"
                    fila.ultimo_error = str(exc)[:500]
                    errores += 1
                    detalle.append({"id": str(fila.id), "estado": "error",
                                    "error": fila.ultimo_error})
                else:
                    fila.estado = "enviado"
                    fila.enviado_en = datetime.now(timezone.utc)
                    fila.ultimo_error = None
                    enviados += 1
                    detalle.append({"id": str(fila.id), "estado": "enviado"})
                await sesion.commit()

            return {"procesados": len(filas), "enviados": enviados,
                    "errores": errores, "ocupado": False, "detalle": detalle}
        except Exception:
            await sesion.rollback()
            raise
        finally:
            if adquirido:
                try:
                    await sesion.execute(select(func.pg_advisory_unlock(LOCK_ID)))
                    await sesion.commit()
                except Exception:
                    log.warning("whatsapp: no se pudo liberar el lock", exc_info=True)


def _texto(fila) -> str:
    return f"{fila.titulo}\n\n{fila.cuerpo}" if fila.cuerpo else fila.titulo


async def resumen(db, estado: str | None = None, limite: int = 50) -> dict:
    """Estado de la cola y cobertura de telefonos para decidir el despliegue."""
    conteo = dict((await db.execute(
        select(WhatsappOutbox.estado, func.count()).group_by(WhatsappOutbox.estado)
    )).all())

    consulta = select(WhatsappOutbox).order_by(WhatsappOutbox.creado_en.desc())
    if estado:
        consulta = consulta.where(WhatsappOutbox.estado == estado)
    items = (await db.execute(consulta.limit(limite))).scalars().all()

    total = (await db.execute(select(func.count()).select_from(Profile))).scalar() or 0
    con_telefono = (await db.execute(
        select(func.count()).select_from(Profile)
        .where(Profile.telefono.isnot(None), Profile.telefono != "")
    )).scalar() or 0

    return {
        "cola": {"borrador": conteo.get("borrador", 0), "pendiente": conteo.get("pendiente", 0),
                 "enviado": conteo.get("enviado", 0), "error": conteo.get("error", 0)},
        "cobertura": {"perfiles": total, "con_telefono": con_telefono, "sin_telefono": total - con_telefono},
        "proveedor": os.getenv("WHATSAPP_PROVIDER") or ("evolution" if evolution.configurado() else None),
        "items": [
            {
                "id": str(i.id), "user_id": str(i.user_id), "evento_id": i.evento_id,
                "telefono": i.telefono, "tipo": i.tipo, "titulo": i.titulo, "cuerpo": i.cuerpo,
                "estado": i.estado, "intentos": i.intentos, "ultimo_error": i.ultimo_error,
                "creado_en": i.creado_en.isoformat() if i.creado_en else None,
                "enviado_en": i.enviado_en.isoformat() if i.enviado_en else None,
            }
            for i in items
        ],
    }
