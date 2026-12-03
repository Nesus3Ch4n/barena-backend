"""Motor determinista de predicciones por torneo.

No usa LLM ni servicios externos: parte de los resultados ya guardados.
- Elo por dupla sobre partidos finalizados de la categoría.
- Forma reciente (últimos 5) y historial directo (H2H).
- Tablas de grupo/general y clasificados según la configuración del torneo.

Todo se calcula en cada consulta, así que se actualiza solo cuando cambian
resultados, horarios o canchas.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.atletas.models import Atleta
from app.equipos.models import Equipo
from app.partidos.models import Partido, SetPartido
from app.rankings.engine import compute_general_rankings, compute_group_rankings
from app.shared.errors import NotFound
from app.torneos.models import Categoria, Grupo, Rama, Torneo

ELO_INICIAL = 1500.0
ELO_K = 32.0
FORMA_N = 5
PESO_FORMA = 0.02      # por punto de diferencia de forma (-1..1)
PESO_H2H = 0.15        # solo con 2+ enfrentamientos previos
PROB_MIN, PROB_MAX = 0.05, 0.95


def ahora_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fecha_key(p: Partido) -> float:
    f = p.finalizado_en or p.fecha_hora
    return f.timestamp() if f else 0.0


def _ganador(p: Partido, sets: list[SetPartido]) -> str | None:
    """Ganador real: campo directo, W o conteo de sets."""
    if p.ganador_id:
        return str(p.ganador_id)
    if p.walkover_equipo_id:
        return str(p.walkover_equipo_id)
    if not p.equipo_local_id or not p.equipo_visit_id:
        return None
    local = sum(1 for s in sets if s.ganador_id and str(s.ganador_id) == str(p.equipo_local_id))
    visit = sum(1 for s in sets if s.ganador_id and str(s.ganador_id) == str(p.equipo_visit_id))
    if local == visit:
        return None
    return str(p.equipo_local_id if local > visit else p.equipo_visit_id)


def _margen_sets(p: Partido, sets: list[SetPartido]) -> int:
    if not p.equipo_local_id or not p.equipo_visit_id:
        return 2
    local = sum(1 for s in sets if s.ganador_id and str(s.ganador_id) == str(p.equipo_local_id))
    visit = sum(1 for s in sets if s.ganador_id and str(s.ganador_id) == str(p.equipo_visit_id))
    return max(1, abs(local - visit))


def _prob_elo(elo_a: float, elo_b: float) -> float:
    return 1.0 / (1.0 + 10 ** ((elo_b - elo_a) / 400.0))


def _elo(partidos: list[Partido], sets_por_partido: dict[str, list[SetPartido]]) -> dict[str, float]:
    """Elo cronológico. El margen de sets escala el K (victoria 2-0 pesa más)."""
    ratings: dict[str, float] = {}
    for p in sorted(partidos, key=_fecha_key):
        local, visit = str(p.equipo_local_id or ""), str(p.equipo_visit_id or "")
        if not local or not visit:
            continue
        ganador = _ganador(p, sets_por_partido.get(str(p.id), []))
        if not ganador:
            continue
        ra, rb = ratings.get(local, ELO_INICIAL), ratings.get(visit, ELO_INICIAL)
        esperado = _prob_elo(ra, rb)
        real = 1.0 if ganador == local else 0.0
        k = ELO_K * (1.0 + 0.5 * (_margen_sets(p, sets_por_partido.get(str(p.id), [])) - 1))
        delta = k * (real - esperado)
        ratings[local] = ra + delta
        ratings[visit] = rb - delta
    return ratings


def _forma(partidos: list[Partido], sets_por_partido: dict[str, list[SetPartido]],
           equipo_id: str) -> list[dict]:
    """Últimos resultados del equipo, del más reciente al más antiguo."""
    salida = []
    for p in sorted(partidos, key=_fecha_key, reverse=True):
        if equipo_id not in (str(p.equipo_local_id), str(p.equipo_visit_id)):
            continue
        ganador = _ganador(p, sets_por_partido.get(str(p.id), []))
        if not ganador:
            continue
        salida.append({
            "partido_id": str(p.id),
            "ganado": ganador == equipo_id,
            "rival_id": str(p.equipo_visit_id if equipo_id == str(p.equipo_local_id) else p.equipo_local_id),
            "fecha": (p.finalizado_en or p.fecha_hora).isoformat() if (p.finalizado_en or p.fecha_hora) else None,
        })
        if len(salida) >= FORMA_N:
            break
    return salida


def _h2h(partidos: list[Partido], sets_por_partido: dict[str, list[SetPartido]],
         a: str, b: str) -> dict:
    victorias_a = victorias_b = 0
    for p in partidos:
        par = {str(p.equipo_local_id), str(p.equipo_visit_id)}
        if par != {a, b}:
            continue
        ganador = _ganador(p, sets_por_partido.get(str(p.id), []))
        if ganador == a:
            victorias_a += 1
        elif ganador == b:
            victorias_b += 1
    return {"jugados": victorias_a + victorias_b, "victorias_local": victorias_a, "victorias_visitante": victorias_b}


def _clamp(x: float) -> float:
    return max(PROB_MIN, min(PROB_MAX, x))


def _confianza(contexto: dict) -> str:
    if contexto["jugados_local"] + contexto["jugados_visitante"] >= 8:
        return "alta"
    if contexto["jugados_local"] + contexto["jugados_visitante"] >= 4:
        return "media"
    return "baja"


def _prediccion(partido: Partido, equipos: dict[str, Equipo], ratings: dict[str, float],
                finalizados: list[Partido], sets_por_partido: dict[str, list[SetPartido]]) -> dict | None:
    local_id, visit_id = str(partido.equipo_local_id or ""), str(partido.equipo_visit_id or "")
    if not local_id or not visit_id or local_id not in equipos or visit_id not in equipos:
        return None
    ra, rb = ratings.get(local_id, ELO_INICIAL), ratings.get(visit_id, ELO_INICIAL)
    prob = _prob_elo(ra, rb)

    forma_local = _forma(finalizados, sets_por_partido, local_id)
    forma_visit = _forma(finalizados, sets_por_partido, visit_id)
    tasa_local = sum(1 for f in forma_local if f["ganado"]) / len(forma_local) if forma_local else 0.5
    tasa_visit = sum(1 for f in forma_visit if f["ganado"]) / len(forma_visit) if forma_visit else 0.5
    prob = _clamp(prob + PESO_FORMA * (tasa_local - tasa_visit))

    h2h = _h2h(finalizados, sets_por_partido, local_id, visit_id)
    if h2h["jugados"] >= 2:
        prob = _clamp((1 - PESO_H2H) * prob + PESO_H2H * (h2h["victorias_local"] / h2h["jugados"]))

    ctx = {
        "jugados_local": len(forma_local),
        "jugados_visitante": len(forma_visit),
    }
    return {
        "local": {"equipo_id": local_id, "nombre": equipos[local_id].nombre, "elo": round(ra, 1)},
        "visitante": {"equipo_id": visit_id, "nombre": equipos[visit_id].nombre, "elo": round(rb, 1)},
        "prob_local": round(prob, 4),
        "prob_visitante": round(1 - prob, 4),
        "favorito_id": local_id if prob >= 0.5 else visit_id,
        "confianza": _confianza(ctx),
        "factores": {
            "elo_local": round(ra, 1),
            "elo_visitante": round(rb, 1),
            "forma_local": [f["ganado"] for f in forma_local],
            "forma_visitante": [f["ganado"] for f in forma_visit],
            "h2h": h2h,
        },
    }


async def _contexto_categoria(db: AsyncSession, categoria: Categoria) -> dict:
    equipo_rows = (await db.execute(select(Equipo).where(Equipo.categoria_id == categoria.id))).scalars().all()
    equipos = {str(e.id): e for e in equipo_rows if e.estado not in ("eliminado", "retirada")}
    grupos = (await db.execute(
        select(Grupo).where(Grupo.categoria_id == categoria.id).order_by(Grupo.orden)
    )).scalars().all()

    finalizados = (await db.execute(
        select(Partido).where(Partido.categoria_id == categoria.id, Partido.estado == "finalizado")
    )).scalars().all()
    pendientes = (await db.execute(
        select(Partido).where(Partido.categoria_id == categoria.id, Partido.estado.in_(("pendiente", "en_curso")))
    )).scalars().all()
    sets_por_partido: dict[str, list[SetPartido]] = {}
    ids = [p.id for p in list(finalizados) + list(pendientes)]
    if ids:
        sets = (await db.execute(
            select(SetPartido).where(SetPartido.partido_id.in_(ids))
            .order_by(SetPartido.partido_id, SetPartido.numero_set)
        )).scalars().all()
        for s in sets:
            sets_por_partido.setdefault(str(s.partido_id), []).append(s)

    return {
        "categoria": categoria,
        "equipos": equipos,
        "grupos": {str(g.id): g for g in grupos},
        "finalizados": list(finalizados),
        "pendientes": sorted(
            pendientes,
            key=lambda p: (p.fecha_hora is None, p.fecha_hora or datetime.max.replace(tzinfo=timezone.utc)),
        ),
        "sets": sets_por_partido,
        "ratings": _elo(list(finalizados), sets_por_partido),
    }


def _clasificados(categoria: Categoria, grupo_rows: list[dict], general: list[dict]) -> list[dict]:
    """Proyección de clasificados: avance directo por grupo + mejores restantes."""
    avance = max(0, categoria.avance_x_grupo or 0)
    por_grupo: dict[str, list[dict]] = {}
    for row in grupo_rows:
        por_grupo.setdefault(row.get("grupo_id") or "", []).append(row)

    directos: list[dict] = []
    for rows in por_grupo.values():
        directos.extend(sorted(rows, key=lambda r: r["posicion"])[:avance])

    orden_general = {r["equipo_id"]: r["posicion"] for r in general}
    directos.sort(key=lambda r: orden_general.get(r["equipo_id"], 10**6))
    limite = categoria.clasificados if categoria.clasificados is not None else len(directos)

    if limite <= len(directos):
        seleccion = [(r, "directo") for r in directos[:limite]]
    else:
        elegidos = {r["equipo_id"] for r in directos}
        resto = [r for r in general if r["equipo_id"] not in elegidos]
        seleccion = [(r, "directo") for r in directos]
        seleccion += [(r, "repechaje") for r in resto[:limite - len(directos)]]

    return [
        {
            "equipo_id": r["equipo_id"],
            "equipo_nombre": r["equipo_nombre"],
            "grupo_nombre": r.get("grupo_nombre"),
            "posicion_general": orden_general.get(r["equipo_id"]),
            "via": via,
        }
        for r, via in seleccion
    ]


def _equipo_out(equipos: dict[str, Equipo], equipo_id: str | None) -> dict | None:
    if not equipo_id:
        return None
    equipo = equipos.get(str(equipo_id))
    return {"equipo_id": str(equipo_id), "nombre": equipo.nombre if equipo else "Por definir"}


async def _categorias_de_torneo(db: AsyncSession, torneo_id: str) -> list[Categoria]:
    return list((await db.execute(
        select(Categoria).join(Rama, Categoria.rama_id == Rama.id)
        .where(Rama.torneo_id == torneo_id).order_by(Categoria.nombre)
    )).scalars().all())


async def _torneo(db: AsyncSession, torneo_id: str) -> Torneo:
    torneo = (await db.execute(select(Torneo).where(Torneo.id == torneo_id))).scalar_one_or_none()
    if not torneo:
        raise NotFound("TORNEO_NOT_FOUND", "Torneo no existe", {"id": torneo_id})
    return torneo


def _partido_out(partido: Partido, equipos: dict[str, Equipo], prediccion: dict | None) -> dict:
    return {
        "partido_id": str(partido.id),
        "categoria_id": str(partido.categoria_id),
        "grupo_id": str(partido.grupo_id) if partido.grupo_id else None,
        "fase": partido.fase,
        "llave": partido.llave,
        "cancha": partido.cancha,
        "fecha_hora": partido.fecha_hora.isoformat() if partido.fecha_hora else None,
        "estado": partido.estado,
        "local": _equipo_out(equipos, partido.equipo_local_id),
        "visitante": _equipo_out(equipos, partido.equipo_visit_id),
        "prediccion": prediccion,
    }


async def _datos_categoria(db: AsyncSession, categoria: Categoria) -> dict:
    contexto = await _contexto_categoria(db, categoria)
    grupo_rows = await compute_group_rankings(db, str(categoria.id))
    general = await compute_general_rankings(db, str(categoria.id))
    clasificados = _clasificados(categoria, grupo_rows, general)

    partidos = [
        _partido_out(
            p, contexto["equipos"],
            _prediccion(p, contexto["equipos"], contexto["ratings"], contexto["finalizados"], contexto["sets"]),
        )
        for p in contexto["pendientes"]
    ]
    return {
        "categoria_id": str(categoria.id),
        "categoria_nombre": categoria.nombre,
        "sets_x_partido": categoria.sets_x_partido,
        "avance_x_grupo": categoria.avance_x_grupo,
        "clasificados_configurados": categoria.clasificados,
        "tabla_grupos": grupo_rows,
        "tabla_general": general,
        "clasificados": clasificados,
        "proximos_partidos": partidos,
        "_equipos": contexto["equipos"],
    }


def _contexto_usuario(user, torneo: Torneo, categorias: list[dict],
                      equipos_por_categoria: dict[str, dict], mis_equipos: set[str]) -> dict:
    """Duplas del usuario y su próximo partido/proyección dentro del torneo."""
    equipos_usuario = [
        {"categoria_id": cat["categoria_id"], "equipo_id": eq_id, "nombre": eq.nombre}
        for cat in categorias
        for eq_id, eq in equipos_por_categoria[cat["categoria_id"]].items()
        if eq_id in mis_equipos
    ]
    ids = {e["equipo_id"] for e in equipos_usuario}
    proximo = None
    for cat in categorias:
        for p in cat["proximos_partidos"]:
            local = (p["local"] or {}).get("equipo_id")
            visit = (p["visitante"] or {}).get("equipo_id")
            if local in ids or visit in ids:
                proximo = {**p, "categoria_nombre": cat["categoria_nombre"]}
                break
        if proximo:
            break

    posiciones = []
    for cat in categorias:
        for eq in equipos_usuario:
            if eq["categoria_id"] != cat["categoria_id"]:
                continue
            general = next((r for r in cat["tabla_general"] if r["equipo_id"] == eq["equipo_id"]), None)
            grupo = next((r for r in cat["tabla_grupos"] if r["equipo_id"] == eq["equipo_id"]), None)
            clasificado = next((c for c in cat["clasificados"] if c["equipo_id"] == eq["equipo_id"]), None)
            posiciones.append({
                **eq,
                "posicion_general": general["posicion"] if general else None,
                "posicion_grupo": grupo["posicion"] if grupo else None,
                "clasificado_actual": clasificado["via"] if clasificado else None,
            })

    return {
        "user_id": str(user.id),
        "torneo_id": str(torneo.id),
        "equipos": equipos_usuario,
        "posiciones": posiciones,
        "proximo_partido": proximo,
    }


async def listar_torneos(db: AsyncSession, user) -> list[dict]:
    torneos = (await db.execute(
        select(Torneo).where((Torneo.publico == True) | (Torneo.organizador_id == user.id))  # noqa: E712
        .order_by(Torneo.creado_en.desc()).limit(50)
    )).scalars().all()
    salida = []
    for t in torneos:
        categorias = await _categorias_de_torneo(db, str(t.id))
        salida.append({
            "torneo_id": str(t.id),
            "nombre": t.nombre,
            "slug": t.slug,
            "estado": t.estado,
            "fecha_inicio": t.fecha_inicio.isoformat() if t.fecha_inicio else None,
            "fecha_fin": t.fecha_fin.isoformat() if t.fecha_fin else None,
            "ciudad": t.ciudad,
            "categorias": [{"id": str(c.id), "nombre": c.nombre} for c in categorias],
        })
    return salida


async def resumen_torneo(db: AsyncSession, torneo_id: str, user) -> dict:
    torneo = await _torneo(db, torneo_id)
    categorias = await _categorias_de_torneo(db, torneo_id)
    datos = [await _datos_categoria(db, c) for c in categorias]
    equipos_por_categoria = {d["categoria_id"]: d.pop("_equipos") for d in datos}
    mis_equipos = await equipos_del_usuario(db, user, torneo_id)
    return {
        "torneo": {
            "torneo_id": str(torneo.id),
            "nombre": torneo.nombre,
            "slug": torneo.slug,
            "estado": torneo.estado,
            "fecha_inicio": torneo.fecha_inicio.isoformat() if torneo.fecha_inicio else None,
            "fecha_fin": torneo.fecha_fin.isoformat() if torneo.fecha_fin else None,
            "ciudad": torneo.ciudad,
            "sede": torneo.sede,
        },
        "categorias": datos,
        "contexto_usuario": _contexto_usuario(user, torneo, datos, equipos_por_categoria, mis_equipos),
        "actualizado_en": ahora_iso(),
    }


async def partidos_torneo(db: AsyncSession, torneo_id: str, user, categoria_id: str | None = None) -> list[dict]:
    await _torneo(db, torneo_id)
    categorias = await _categorias_de_torneo(db, torneo_id)
    if categoria_id:
        categorias = [c for c in categorias if str(c.id) == categoria_id]
    salida = []
    for categoria in categorias:
        contexto = await _contexto_categoria(db, categoria)
        for p in contexto["pendientes"]:
            prediccion = _prediccion(p, contexto["equipos"], contexto["ratings"],
                                     contexto["finalizados"], contexto["sets"])
            salida.append({**_partido_out(p, contexto["equipos"], prediccion),
                           "categoria_nombre": categoria.nombre})
    salida.sort(key=lambda p: (p["fecha_hora"] is None, p["fecha_hora"] or ""))
    return salida


async def predecir_partido(db: AsyncSession, partido_id: str) -> dict:
    partido = (await db.execute(select(Partido).where(Partido.id == partido_id))).scalar_one_or_none()
    if not partido:
        raise NotFound("PARTIDO_NOT_FOUND", "Partido no existe", {"id": partido_id})
    categoria = (await db.execute(select(Categoria).where(Categoria.id == partido.categoria_id))).scalar_one_or_none()
    if not categoria:
        raise NotFound("CATEGORIA_NOT_FOUND", "Categoría no existe", {"id": str(partido.categoria_id)})
    contexto = await _contexto_categoria(db, categoria)
    prediccion = _prediccion(partido, contexto["equipos"], contexto["ratings"],
                             contexto["finalizados"], contexto["sets"])
    return {
        **_partido_out(partido, contexto["equipos"], prediccion),
        "categoria_nombre": categoria.nombre,
        "actualizado_en": ahora_iso(),
    }


async def equipos_del_usuario(db: AsyncSession, user, torneo_id: str) -> set[str]:
    """IDs de equipos donde el usuario está inscrito como atleta dentro del torneo."""
    rows = (await db.execute(
        select(Atleta.equipo_id)
        .join(Equipo, Atleta.equipo_id == Equipo.id)
        .join(Categoria, Equipo.categoria_id == Categoria.id)
        .join(Rama, Categoria.rama_id == Rama.id)
        .where(Atleta.user_id == user.id, Rama.torneo_id == torneo_id)
    )).scalars().all()
    return {str(r) for r in rows}
