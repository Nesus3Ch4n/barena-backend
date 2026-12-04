"""Cola de salida de WhatsApp en modo borrador.

No envia nada: guarda el mensaje con el mismo evento que la notificacion
in-app, listo para un proveedor futuro. Best-effort: nunca rompe el flujo de
negocio que origino la notificacion.
"""
import logging
import os
import re

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.auth.models import Profile
from app.shared.database import AsyncSessionLocal
from app.whatsapp.models import WhatsappOutbox

log = logging.getLogger("servetrack.whatsapp")

_session_factory = AsyncSessionLocal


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
            # shortcut: sin proveedor elegido todo queda en 'borrador';
            # cuando exista adaptador, procesar esta cola y pasar a 'enviado'.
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
        "proveedor": os.getenv("WHATSAPP_PROVIDER") or None,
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
