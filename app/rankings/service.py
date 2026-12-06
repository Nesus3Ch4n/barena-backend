from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select


async def registrar_historial_clasificacion(db: AsyncSession, torneo_id: str) -> int:
    """Único punto de escritura de `clasificacion_historial` (migración 019).

    Calcula la clasificación final con el motor Python (fuente de verdad) y
    guarda una fila por atleta, torneo y categoría. Idempotente: reescribe la
    posición si el torneo vuelve a calcularse.
    """
    from sqlalchemy import text
    from app.rankings.engine import compute_general_rankings, criterios_de_torneo, criterios_label
    from app.torneos.models import Torneo, Rama, Categoria
    from app.atletas.models import Atleta

    res = await db.execute(select(Torneo).where(Torneo.id == torneo_id))
    torneo = res.scalar_one_or_none()
    if not torneo:
        return 0
    criterio = criterios_label(criterios_de_torneo(torneo))
    res = await db.execute(
        select(Categoria.id).join(Rama, Categoria.rama_id == Rama.id).where(Rama.torneo_id == torneo_id)
    )
    categorias = [c for (c,) in res.all()]
    if not categorias:
        return 0

    filas: list[tuple[str, str, int]] = []  # (categoria_id, equipo_id, posicion)
    for categoria_id in categorias:
        for row in await compute_general_rankings(db, categoria_id):
            filas.append((categoria_id, str(row["equipo_id"]), int(row["posicion"] or 0)))
    if not filas:
        return 0

    equipo_ids = {eq for _, eq, _ in filas}
    res = await db.execute(select(Atleta.id, Atleta.equipo_id).where(Atleta.equipo_id.in_(equipo_ids)))
    atletas_por_equipo: dict[str, list[str]] = {}
    for atleta_id, eq in res.all():
        atletas_por_equipo.setdefault(str(eq), []).append(str(atleta_id))

    escritas = 0
    for categoria_id, equipo_id, posicion in filas:
        for atleta_id in atletas_por_equipo.get(equipo_id, []):
            await db.execute(
                text(
                    "INSERT INTO clasificacion_historial (torneo_id, categoria_id, equipo_id, atleta_id, posicion, criterio) "
                    "VALUES (:torneo_id, :categoria_id, :equipo_id, :atleta_id, :posicion, :criterio) "
                    "ON CONFLICT (torneo_id, categoria_id, atleta_id) DO UPDATE SET "
                    "equipo_id = EXCLUDED.equipo_id, posicion = EXCLUDED.posicion, "
                    "criterio = EXCLUDED.criterio, registrado_en = now()"
                ),
                {"torneo_id": torneo_id, "categoria_id": categoria_id, "equipo_id": equipo_id,
                 "atleta_id": atleta_id, "posicion": posicion, "criterio": criterio},
            )
            escritas += 1
    await db.flush()
    return escritas


async def global_ranking(db: AsyncSession, limit: int = 50):
    """Ranking global del circuito: suma los puntos de clasificación por dupla.

    Usa pg/pe/pp de la caché rankings_general (actualizada por los triggers de
    resultados) y aplica los puntos por resultado configurados en cada torneo.
    """
    from app.rankings.models import RankingGeneral
    from app.rankings.engine import normalizar_puntos
    from app.torneos.models import Rama, Categoria, Torneo
    from app.equipos.models import Equipo
    from app.atletas.models import Atleta

    rows = (await db.execute(
        select(
            RankingGeneral.equipo_id,
            RankingGeneral.pg,
            RankingGeneral.pe,
            RankingGeneral.pp,
            Rama.torneo_id,
            Equipo.nombre,
            Equipo.ciudad,
            Torneo.config_visibilidad,
        )
        .join(Categoria, RankingGeneral.categoria_id == Categoria.id)
        .join(Rama, Categoria.rama_id == Rama.id)
        .join(Torneo, Rama.torneo_id == Torneo.id)
        .join(Equipo, Equipo.id == RankingGeneral.equipo_id)
        .where(Torneo.publico == True, Torneo.archivado_en.is_(None), Equipo.estado == "aprobado")
    )).all()
    if not rows:
        return []

    equipo_ids = {r[0] for r in rows}
    atletas = (await db.execute(
        select(Atleta.equipo_id, Atleta.nombre_completo).where(Atleta.equipo_id.in_(equipo_ids))
    )).all()
    nombres: dict = {}
    for eq_id, nombre in atletas:
        nombres.setdefault(eq_id, []).append(nombre)

    acumulado: dict = {}
    for equipo_id, pg, pe, pp, torneo_id, equipo_nombre, ciudad, config_visibilidad in rows:
        config = config_visibilidad if isinstance(config_visibilidad, dict) else {}
        clasificacion = config.get("clasificacion") if isinstance(config.get("clasificacion"), dict) else {}
        puntos = normalizar_puntos(clasificacion.get("puntos"))
        pts = (pg or 0) * puntos["ganado"] + (pe or 0) * puntos["empatado"] + (pp or 0) * puntos["perdido"]
        jugadores = tuple(sorted(nombres.get(equipo_id) or []))
        clave = ("dupla", jugadores) if jugadores else ("equipo", equipo_id)
        item = acumulado.setdefault(clave, {
            "equipo_id": equipo_id,
            "nombre": " / ".join(jugadores) or equipo_nombre,
            "ciudad": ciudad,
            "pts": 0,
            "torneos": set(),
        })
        item["pts"] += pts
        item["torneos"].add(torneo_id)

    ordenados = sorted(acumulado.values(), key=lambda x: (-x["pts"], x["nombre"]))
    return [{
        "posicion": pos,
        "equipo_id": str(x["equipo_id"]),
        "nombre": x["nombre"],
        "ciudad": x["ciudad"],
        "pts": x["pts"],
        "torneos": len(x["torneos"]),
    } for pos, x in enumerate(ordenados[:limit], start=1)]
