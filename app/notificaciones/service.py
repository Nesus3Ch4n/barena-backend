"""Emisor central de notificaciones in-app.

Best-effort: nunca propaga errores al flujo de negocio. Cada escritura usa su
propia sesión y el par (user_id, evento_id) evita duplicados por reintentos.
"""
import hashlib
import logging
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.shared.database import AsyncSessionLocal
from app.notificaciones.models import Notificacion

log = logging.getLogger("servetrack.notificaciones")

# Inyectable en pruebas; en producción es el maker de la app.
_session_factory = AsyncSessionLocal

TIPO_POR_EVENTO = {
    "registration.confirmed": "inscripcion",
    "tournament.announcement.published": "comunicado",
    "match.scheduled": "proximo_partido",
    "match.updated": "cambio_horario",
    "match.cancelled": "cancelado",
    "match.walkover.confirmed": "walkover",
    "match.judge.assigned": "asignacion",
}

ETIQUETAS_CAMBIO = {
    "cancha": "Cancha",
    "fecha_hora": "Hora",
    "arbitro_id": "Juez",
    "equipo_local_id": "Dupla local",
    "equipo_visit_id": "Dupla visitante",
    "estado": "Estado",
    "resultado_tipo": "Resultado",
}


def clave_evento(evento: str, entidad_id: str, version: str = "", sufijo: str = "") -> str:
    partes = [evento, str(entidad_id)]
    if version:
        partes.append(str(version))
    if sufijo:
        partes.append(str(sufijo))
    return ":".join(partes)[:120]


def version_de(campos: dict) -> str:
    crudo = "|".join(f"{k}={campos.get(k)}" for k in sorted(campos))
    return hashlib.sha1(crudo.encode("utf-8")).hexdigest()[:12]


def _normalizar(valor) -> str:
    if valor is None:
        return ""
    if isinstance(valor, datetime):
        return valor.isoformat()
    return str(valor)


def calcular_cambios(antes: dict, despues: dict) -> dict:
    """Solo devuelve los campos relevantes que realmente cambiaron."""
    return {
        k: {"antes": _normalizar(antes.get(k)), "despues": _normalizar(despues.get(k))}
        for k in ETIQUETAS_CAMBIO
        if _normalizar(antes.get(k)) != _normalizar(despues.get(k))
    }


def texto_cambios(cambios: dict) -> str:
    return "\n".join(
        f"- {ETIQUETAS_CAMBIO.get(k, k)}: {v['antes'] or '—'} → {v['despues'] or '—'}"
        for k, v in sorted(cambios.items())
    )


async def emitir(user_id, evento_id, tipo, titulo, cuerpo=None, *, partido_id=None,
                 torneo_id=None, entidad_tipo=None, entidad_id=None, metadata=None,
                 importante=False) -> bool:
    """Escribe una notificación. Devuelve False si ya existía o si falló."""
    if not user_id or not evento_id:
        return False
    try:
        async with _session_factory() as sesion:
            ya = await sesion.execute(
                select(Notificacion.id).where(
                    Notificacion.user_id == str(user_id),
                    Notificacion.evento_id == evento_id,
                )
            )
            if ya.scalar_one_or_none():
                return False
            sesion.add(Notificacion(
                user_id=str(user_id),
                evento_id=evento_id,
                tipo=tipo,
                titulo=str(titulo)[:120],
                cuerpo=(cuerpo or "")[:2000],
                partido_id=partido_id,
                torneo_id=torneo_id,
                entidad_tipo=entidad_tipo,
                entidad_id=str(entidad_id)[:120] if entidad_id else None,
                datos=metadata or {},
                importante=bool(importante),
            ))
            await sesion.commit()
    except IntegrityError:
        return False
    except Exception:
        log.warning("notificación no entregada user=%s evento=%s", user_id, evento_id, exc_info=True)
        return False
    try:
        from app.whatsapp.service import encolar
        await encolar(
            user_id, evento_id, tipo, titulo, cuerpo,
            metadata=metadata, partido_id=partido_id, torneo_id=torneo_id,
        )
    except Exception:
        log.warning("whatsapp no encolado user=%s evento=%s", user_id, evento_id, exc_info=True)
    return True


async def emitir_para(user_ids, evento_id, tipo, titulo, cuerpo=None, **kwargs) -> int:
    entregadas = 0
    vistos = set()
    for uid in user_ids:
        uid = str(uid) if uid else ""
        if not uid or uid in vistos:
            continue
        vistos.add(uid)
        if await emitir(uid, evento_id, tipo, titulo, cuerpo, **kwargs):
            entregadas += 1
    return entregadas


# ---------------------------------------------------------------------------
# Inscripción confirmada
# ---------------------------------------------------------------------------

async def contexto_equipo(db, equipo_id: str) -> dict:
    from app.torneos.models import Categoria, Rama, Torneo
    from app.equipos.models import Equipo
    from app.atletas.models import Atleta

    res = await db.execute(select(Equipo).where(Equipo.id == equipo_id))
    equipo = res.scalar_one_or_none()
    if not equipo:
        return {}
    res = await db.execute(select(Categoria).where(Categoria.id == equipo.categoria_id))
    cat = res.scalar_one_or_none()
    torneo_nombre = None
    torneo_id = None
    if cat:
        res = await db.execute(
            select(Torneo.id, Torneo.nombre).join(Rama, Rama.torneo_id == Torneo.id)
            .where(Rama.id == cat.rama_id)
        )
        fila = res.first()
        if fila:
            torneo_id, torneo_nombre = str(fila[0]), fila[1]
    res = await db.execute(
        select(Atleta.user_id, Atleta.nombre_completo, Atleta.posicion).where(
            Atleta.equipo_id == equipo_id, Atleta.user_id.isnot(None)
        )
    )
    return {
        "equipo_id": equipo_id,
        "equipo_nombre": equipo.nombre,
        "torneo_id": torneo_id,
        "torneo": torneo_nombre or "el torneo",
        "categoria": cat.nombre if cat else None,
        "estado": equipo.estado,
        "inscrito_en": equipo.inscrito_en.isoformat() if equipo.inscrito_en else None,
        "atletas": [
            {"user_id": str(r[0]), "nombre": r[1], "posicion": r[2]}
            for r in res.fetchall()
        ],
    }


async def notificar_bienvenida(ctx: dict) -> int:
    if ctx.get("estado") != "aprobado" or not ctx.get("atletas"):
        return 0
    metadata = {
        "torneo": ctx["torneo"],
        "categoria": ctx.get("categoria"),
        "dupla": ctx["equipo_nombre"],
        "fecha_inscripcion": ctx.get("inscrito_en"),
        "estado": ctx.get("estado"),
    }
    cuerpo = (
        f"Tu inscripción al torneo {ctx['torneo']} ha sido confirmada. Ya formas parte de la "
        f"competencia. Consulta aquí la información y las novedades del evento."
    )
    return await emitir_para(
        [a["user_id"] for a in ctx["atletas"]],
        clave_evento("registration.confirmed", ctx["equipo_id"]),
        TIPO_POR_EVENTO["registration.confirmed"],
        "¡Bienvenido al torneo!",
        cuerpo,
        torneo_id=ctx.get("torneo_id"),
        entidad_tipo="equipo",
        entidad_id=ctx["equipo_id"],
        metadata=metadata,
    )


# ---------------------------------------------------------------------------
# Comunicados del organizador
# ---------------------------------------------------------------------------

async def notificar_comunicado(torneo_id, destino: str, titulo: str, mensaje: str,
                               user_ids, publicacion_id: str, fecha: str) -> int:
    return await emitir_para(
        user_ids,
        clave_evento("tournament.announcement.published", publicacion_id),
        TIPO_POR_EVENTO["tournament.announcement.published"],
        titulo,
        mensaje,
        torneo_id=torneo_id,
        entidad_tipo="comunicado",
        entidad_id=publicacion_id,
        metadata={"destino": destino, "fecha_publicacion": fecha},
        importante=True,
    )


# ---------------------------------------------------------------------------
# Partidos
# ---------------------------------------------------------------------------

async def contexto_partido(db, partido) -> dict:
    from app.torneos.models import Categoria, Rama, Torneo
    from app.equipos.models import Equipo
    from app.atletas.models import Atleta
    from app.auth.models import Profile

    res = await db.execute(select(Categoria).where(Categoria.id == partido.categoria_id))
    cat = res.scalar_one_or_none()
    torneo_id, torneo_nombre = None, None
    if cat:
        res = await db.execute(
            select(Rama.torneo_id, Torneo.nombre).join(Torneo, Torneo.id == Rama.torneo_id)
            .where(Rama.id == cat.rama_id)
        )
        fila = res.first()
        if fila:
            torneo_id, torneo_nombre = str(fila[0]), fila[1]
    ids = [i for i in (partido.equipo_local_id, partido.equipo_visit_id) if i]
    equipos = {}
    if ids:
        res = await db.execute(select(Equipo).where(Equipo.id.in_(ids)))
        equipos = {str(e.id): e.nombre for e in res.scalars().all()}
    uids_local, uids_visit = [], []
    if ids:
        res = await db.execute(
            select(Atleta.user_id, Atleta.equipo_id).where(
                Atleta.equipo_id.in_(ids), Atleta.user_id.isnot(None)
            )
        )
        for uid, equipo_id in res.fetchall():
            (uids_visit if str(equipo_id) == str(partido.equipo_visit_id) else uids_local).append(str(uid))
    juez = None
    if partido.arbitro_id:
        try:
            res = await db.execute(
                select(Profile.nombre_completo).where(Profile.id == str(partido.arbitro_id))
            )
            juez = res.scalar_one_or_none()
        except Exception:
            juez = None
    fecha = partido.fecha_hora.isoformat() if partido.fecha_hora else None
    campos = {
        "cancha": partido.cancha,
        "fecha_hora": fecha,
        "arbitro_id": partido.arbitro_id,
        "equipo_local_id": partido.equipo_local_id,
        "equipo_visit_id": partido.equipo_visit_id,
        "estado": partido.estado,
        "resultado_tipo": getattr(partido, "resultado_tipo", None),
    }
    return {
        "partido_id": str(partido.id),
        "torneo_id": torneo_id,
        "torneo": torneo_nombre or "el torneo",
        "categoria": cat.nombre if cat else None,
        "identificacion": f"{partido.fase} {partido.llave}".strip() or "Partido",
        "fase": partido.fase,
        "local_id": str(partido.equipo_local_id) if partido.equipo_local_id else None,
        "visit_id": str(partido.equipo_visit_id) if partido.equipo_visit_id else None,
        "local": equipos.get(str(partido.equipo_local_id), "—"),
        "visit": equipos.get(str(partido.equipo_visit_id), "—"),
        "cancha": partido.cancha,
        "fecha_hora": fecha,
        "juez": juez,
        "estado": partido.estado,
        "resultado_tipo": campos["resultado_tipo"],
        "uids_local": uids_local,
        "uids_visit": uids_visit,
        "version": version_de(campos),
        "campos": campos,
    }


def _detalles_base(ctx: dict) -> str:
    return (
        f"- Torneo: {ctx['torneo']}\n"
        f"- Partido: {ctx['identificacion']}\n"
        f"- Tu dupla: {{dupla}}\n"
        f"- Dupla contrincante: {{rival}}\n"
        f"- Hora: {ctx['fecha_hora'] or 'por definir'}\n"
        f"- Cancha: {ctx['cancha'] or 'por definir'}\n"
        f"- Juez: {ctx['juez'] or 'por asignar'}"
    )


async def notificar_partido(ctx: dict, evento: str, cambios: dict = None,
                            detalle: dict = None) -> int:
    cambios = cambios or {}
    detalle = detalle or {}
    if not ctx.get("partido_id"):
        return 0
    uids = list(dict.fromkeys(ctx.get("uids_local", []) + ctx.get("uids_visit", [])))
    if not uids:
        return 0
    entregadas = 0
    for uid in uids:
        es_local = uid in ctx.get("uids_local", [])
        dupla = ctx["local"] if es_local else ctx["visit"]
        rival = ctx["visit"] if es_local else ctx["local"]
        base = _detalles_base(ctx).replace("{dupla}", dupla).replace("{rival}", rival)
        metadata = {
            "torneo": ctx["torneo"], "torneo_id": ctx.get("torneo_id"),
            "partido": ctx["identificacion"], "dupla": dupla, "rival": rival,
            "cancha": ctx.get("cancha"), "hora": ctx.get("fecha_hora"),
            "juez": ctx.get("juez"), "estado": ctx.get("estado"),
            "cambios": cambios, **detalle,
        }
        if evento == "match.scheduled":
            tipo, titulo = "proximo_partido", "¡Tu próximo partido está programado!"
            cuerpo = (f"Tu dupla tiene un próximo encuentro contra {rival}.\nInformación:\n"
                      f"{base}\n\nConsulta el módulo de partidos para conocer todos los detalles.")
        elif evento == "match.updated":
            tipo, titulo = "cambio_horario", "Actualización de tu partido"
            cuerpo = (f"Tu partido contra {rival} cambió:\n{texto_cambios(cambios)}\n\n"
                      f"Información actualizada:\n{base}")
        elif evento == "match.cancelled":
            tipo, titulo = "cancelado", "Partido cancelado"
            motivo = detalle.get("motivo")
            cuerpo = (f"El partido {ctx['identificacion']} del torneo {ctx['torneo']} fue cancelado."
                      + (f" Motivo: {motivo}." if motivo else "")
                      + f"\n\nInformación:\n{base}\n\nConsulta el centro en vivo para ver nuevas programaciones.")
        elif evento == "match.walkover.confirmed":
            tipo, titulo = "walkover", "Actualización de partido — Walkover"
            no_presentado = detalle.get("dupla_no_presentada") or "—"
            beneficiado = detalle.get("dupla_beneficiada") or "—"
            cuerpo = (
                f"El partido {ctx['identificacion']} del torneo {ctx['torneo']} fue registrado como W.\n"
                f"Información:\n- Duplas involucradas: {ctx['local']} vs. {ctx['visit']}.\n"
                f"- Dupla que no se presentó: {no_presentado}.\n"
                f"- Dupla beneficiada: {beneficiado}.\n"
                f"- Cancha: {ctx['cancha'] or 'por definir'}.\n"
                f"- Hora programada: {ctx['fecha_hora'] or 'por definir'}.\n"
                f"- Estado: Partido definido por W.\n\n"
                f"La programación estimada de esta cancha podría modificarse. Consulta el centro en vivo "
                f"para conocer las próximas actualizaciones."
            )
        else:
            return 0
        if await emitir(
            uid, clave_evento(evento, ctx["partido_id"], ctx["version"]),
            tipo, titulo, cuerpo,
            partido_id=ctx["partido_id"], torneo_id=ctx.get("torneo_id"),
            entidad_tipo="partido", entidad_id=ctx["partido_id"],
            metadata=metadata, importante=evento in ("match.cancelled", "match.walkover.confirmed"),
        ):
            entregadas += 1
    return entregadas


async def notificar_juez(ctx: dict, arbitro_id, fase: str) -> bool:
    """Mantiene el aviso histórico al juez y añade contexto del partido."""
    if not ctx.get("partido_id") or not arbitro_id:
        return False
    cuerpo = (
        f"Torneo: {ctx['torneo']}\nCategoría: {ctx.get('categoria') or '—'}\n"
        f"Partido: {ctx['identificacion']}\nHora: {ctx['fecha_hora'] or 'por definir'}\n"
        f"Cancha: {ctx['cancha'] or 'por definir'}"
    )
    return await emitir(
        str(arbitro_id),
        clave_evento("match.judge.assigned", ctx["partido_id"], str(arbitro_id)),
        TIPO_POR_EVENTO["match.judge.assigned"],
        f"Te asignaron un partido ({fase})",
        cuerpo,
        partido_id=ctx["partido_id"], torneo_id=ctx.get("torneo_id"),
        entidad_tipo="partido", entidad_id=ctx["partido_id"],
        metadata={"torneo": ctx["torneo"], "cancha": ctx.get("cancha"), "hora": ctx.get("fecha_hora")},
    )


def version_actual() -> str:
    return datetime.now(timezone.utc).isoformat()
