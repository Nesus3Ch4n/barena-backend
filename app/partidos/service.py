import itertools, math, random
from datetime import datetime, timezone
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete, desc, or_, func, text
from app.partidos.models import Partido, SetPartido, PartidoEvento
from app.torneos.models import Categoria, Grupo, Rama
from app.equipos.models import Equipo
from app.atletas.models import Atleta
from app.shared.errors import AppError, NotFound, BadRequest

# Fase que le sigue a cada fase de eliminación directa (auto-avance del ganador).
NEXT_FASE = {
    "treintaidosavos": "dieciseisavos",
    "dieciseisavos": "octavos",
    "octavos": "cuartos",
    "cuartos": "semi",
    "semi": "final",
    "final": None,
    "tercer_puesto": None,
}
# Fases de eliminación directa (perdedores de semi pasan a 3er puesto).
FASES_ELIMINATORIA = ["treintaidosavos", "dieciseisavos", "octavos", "cuartos", "semi", "final", "tercer_puesto"]
# Nombre de fase según cantidad de llaves de ese nivel (m = llaves).
FASE_POR_LLAVES = {1: "final", 2: "semi", 4: "cuartos", 8: "octavos", 16: "dieciseisavos", 32: "treintaidosavos"}

async def _deduplicar_partidos_grupo(db: AsyncSession, partidos: list[Partido]) -> int:
    """Elimina pendientes duplicados del mismo cruce y grupo, conservando
    el que tiene programación o resultado."""
    cruces: dict = {}
    for p in partidos:
        if not p.equipo_local_id or not p.equipo_visit_id:
            continue
        clave = (p.grupo_id, tuple(sorted((p.equipo_local_id, p.equipo_visit_id))))
        cruces.setdefault(clave, []).append(p)
    borrados = 0
    for filas in cruces.values():
        if len(filas) < 2:
            continue
        filas.sort(key=lambda p: (p.estado != "pendiente", bool(p.fecha_hora), bool(p.cancha), bool(p.arbitro_id)), reverse=True)
        for p in filas[1:]:
            if p.estado == "pendiente":
                await db.delete(p)
                borrados += 1
    return borrados

def _es_potencia_de_2(n):
    return n != 0 and (n & (n - 1)) == 0

def _siguiente_pot2(n):
    p = 1
    while p < max(n, 2):
        p <<= 1
    return p

def _seats_por_seed(n):
    """Devuelve la lista de asientos (1-based) por seed para armar una llave
    balanceada: seed 1 y 2 nunca chocan antes de la final."""
    seats = [1]
    while len(seats) < n:
        prev = list(seats)
        seats = [2 * x for x in prev] + [2 * x - 1 for x in reversed(prev)]
    return seats

def _orden_siembra(n: int) -> list[int]:
    """Orden oficial de siembra por slot (1-based). Para 16:
    1,16,8,9,5,12,13,4,2,15,7,10,6,11,14,3 -> O1..O8 alimentan Q1..Q4
    y la final queda centrada. Para 8/32 se usa el orden balanceado
    equivalente (1 y 2 solo pueden cruzarse en la final)."""
    if n == 16:
        return [1, 16, 8, 9, 5, 12, 13, 4, 2, 15, 7, 10, 6, 11, 14, 3]
    orden = [1, 2]
    while len(orden) < max(n, 2):
        m = len(orden) * 2
        orden = [x for s in orden for x in (s, m + 1 - s)]
    return orden[: max(n, 2)]

def _fase_de_llaves(m):
    return FASE_POR_LLAVES.get(m, "ronda")

async def generar_fixture(db: AsyncSession, categoria_id: str, bracket_tipo: str = None, crear_grupos: bool = True, sincronizar_grupos: bool = False) -> list[Partido]:
    res = await db.execute(select(Categoria).where(Categoria.id == categoria_id))
    cat = res.scalar_one_or_none()
    if not cat:
        raise NotFound("CATEGORIA_NOT_FOUND", "Categoria no existe", {"id": categoria_id})

    res = await db.execute(select(Equipo).where(Equipo.categoria_id == categoria_id, Equipo.estado == "aprobado"))
    equipos = res.scalars().all()
    if len(equipos) < 2:
        raise AppError(400, "EQUIPOS_INSUFICIENTES", "Se necesitan al menos 2 equipos aprobados", {"count": len(equipos)})

    # bracket_tipo override or from categoria
    efectivo_bracket = bracket_tipo or getattr(cat, "bracket_tipo", "general") or "general"
    if efectivo_bracket not in ("general", "diamante", "oro", "diamante_oro"):
        efectivo_bracket = "general"

    if cat.formato == "eliminatoria":
        await db.execute(delete(Partido).where(Partido.categoria_id == categoria_id, Partido.estado == "pendiente"))

    partidos_creados = []

    def _pair_and_create(eqs_sorted, btype):
        # 1 vs last, 2 vs penultimo...
        n = len(eqs_sorted)
        fase = "cuartos" if n > 4 else "semi" if n > 2 else "final"
        for i in range(n // 2):
            a = eqs_sorted[i]
            b = eqs_sorted[n - 1 - i]
            p = Partido(categoria_id=categoria_id, fase=fase, equipo_local_id=a.id, equipo_visit_id=b.id, estado="pendiente", bracket_tipo=btype, orden_en_round=i)
            db.add(p)
            partidos_creados.append(p)

    if cat.formato in ("grupos", "round_robin"):
        n = cat.equipos_x_grupo
        num_grupos = math.ceil(len(equipos) / n)
        res = await db.execute(select(Grupo).where(Grupo.categoria_id == categoria_id))
        grupos = list(res.scalars().all())
        if sincronizar_grupos or (crear_grupos and len(grupos) != num_grupos):
            # Sync total: elimina grupos sobrantes con sus partidos pendientes,
            # crea los faltantes y reasigna equipos huerfanos.
            if sincronizar_grupos and len(grupos) > num_grupos:
                sobrantes = sorted(grupos, key=lambda g: g.orden or 0)[num_grupos:]
                for g in sobrantes:
                    res_p = await db.execute(select(Partido).where(Partido.grupo_id == g.id, Partido.estado != "pendiente"))
                    if res_p.scalars().first():
                        raise AppError(400, "GRUPO_CON_PARTIDOS", "El grupo tiene partidos en juego o finalizados", {"grupo": g.nombre})
                    await db.execute(delete(Partido).where(Partido.grupo_id == g.id))
                    res_eq = await db.execute(select(Equipo).where(Equipo.grupo_id == g.id))
                    for eq in res_eq.scalars().all():
                        eq.grupo_id = None
                    await db.delete(g)
                await db.flush()
                res = await db.execute(select(Grupo).where(Grupo.categoria_id == categoria_id).order_by(Grupo.orden))
                grupos = list(res.scalars().all())
            if len(grupos) != num_grupos:
                await db.execute(delete(Grupo).where(Grupo.categoria_id == categoria_id))
                await db.flush()
                grupos = []
                for i in range(num_grupos):
                    g = Grupo(categoria_id=categoria_id, nombre=chr(65+i), orden=i+1)
                    db.add(g)
                    grupos.append(g)
                await db.flush()

        # Shuffle per category for randomness
        random.seed(str(categoria_id).encode())
        equipos_sorted = sorted(equipos, key=lambda e: e.seed or 999)
        random.shuffle(equipos_sorted)
        for idx, eq in enumerate(equipos_sorted):
            if not eq.grupo_id:
                eq.grupo_id = grupos[idx % num_grupos].id
        await db.flush()

        # Conserva los partidos existentes (con su programación y resultados)
        # y crea solo los pares que falten. Nunca duplica un mismo cruce.
        equipo_ids = {e.id for e in equipos}
        grupo_ids = {g.id for g in grupos}
        res = await db.execute(select(Partido).where(
            Partido.categoria_id == categoria_id,
            Partido.fase == "grupos",
        ))
        existentes = list(res.scalars().all())
        for p in existentes:
            if p.estado != "pendiente":
                continue
            if p.equipo_local_id not in equipo_ids or p.equipo_visit_id not in equipo_ids or p.grupo_id not in grupo_ids:
                await db.delete(p)
        await db.flush()
        res = await db.execute(select(Partido).where(
            Partido.categoria_id == categoria_id,
            Partido.fase == "grupos",
        ))
        existentes = list(res.scalars().all())
        await _deduplicar_partidos_grupo(db, existentes)
        await db.flush()
        pares = {
            (p.grupo_id, tuple(sorted((p.equipo_local_id, p.equipo_visit_id))))
            for p in existentes
            if p.equipo_local_id and p.equipo_visit_id
        }
        for grupo in grupos:
            res = await db.execute(select(Equipo).where(Equipo.grupo_id == grupo.id))
            eqs = res.scalars().all()
            for a, b in itertools.combinations(eqs, 2):
                if (grupo.id, tuple(sorted((a.id, b.id)))) in pares:
                    continue
                p = Partido(categoria_id=categoria_id, grupo_id=grupo.id, fase="grupos", equipo_local_id=a.id, equipo_visit_id=b.id, estado="pendiente", bracket_tipo="general")
                db.add(p)
                partidos_creados.append(p)
        await db.flush()

    elif cat.formato == "eliminatoria":
        if len(equipos) % 2 != 0:
            raise AppError(400, "EQUIPOS_IMPAR", "Formato eliminatoria requiere número par de equipos", {"count": len(equipos)})
        equipos_sorted = sorted(equipos, key=lambda e: e.seed or 999)
        # diamante/oro split
        if efectivo_bracket == "diamante_oro":
            mid = (len(equipos_sorted) + 1) // 2
            diamante = equipos_sorted[:mid]
            oro = equipos_sorted[mid:]
            _pair_and_create(diamante, "diamante")
            _pair_and_create(oro, "oro")
        elif efectivo_bracket == "diamante":
            mid = (len(equipos_sorted) + 1) // 2
            diamante = equipos_sorted[:mid]
            if len(diamante) % 2 != 0:
                raise AppError(400, "EQUIPOS_IMPAR", "Diamante requiere número par", {"count": len(diamante)})
            _pair_and_create(diamante, "diamante")
        elif efectivo_bracket == "oro":
            mid = (len(equipos_sorted) + 1) // 2
            oro = equipos_sorted[mid:]
            if len(oro) % 2 != 0:
                raise AppError(400, "EQUIPOS_IMPAR", "Oro requiere número par", {"count": len(oro)})
            _pair_and_create(oro, "oro")
        else:  # general
            _pair_and_create(equipos_sorted, "general")
        await db.flush()

    await db.flush()
    return partidos_creados

async def actualizar_grupo(db: AsyncSession, categoria_id: str, grupo_id: str, data: dict) -> Grupo:
    res = await db.execute(select(Grupo).where(Grupo.id == grupo_id, Grupo.categoria_id == categoria_id))
    grupo = res.scalar_one_or_none()
    if not grupo:
        raise NotFound("GRUPO_NOT_FOUND", "Grupo no existe", {"id": grupo_id})
    if data.get("nombre"):
        nombre = data["nombre"].strip().upper()[:10]
        res2 = await db.execute(select(Grupo).where(Grupo.categoria_id == grupo.categoria_id, Grupo.nombre == nombre, Grupo.id != grupo_id))
        if res2.scalar_one_or_none():
            raise AppError(400, "GRUPO_DUPLICADO", "Ya existe un grupo con ese nombre", {"nombre": nombre})
        grupo.nombre = nombre
    if data.get("orden") is not None:
        grupo.orden = data["orden"]
    await db.flush()
    return grupo

async def eliminar_grupo(db: AsyncSession, categoria_id: str, grupo_id: str) -> None:
    res = await db.execute(select(Grupo).where(Grupo.id == grupo_id, Grupo.categoria_id == categoria_id))
    grupo = res.scalar_one_or_none()
    if not grupo:
        raise NotFound("GRUPO_NOT_FOUND", "Grupo no existe", {"id": grupo_id})
    res_p = await db.execute(select(Partido).where(Partido.grupo_id == grupo_id, Partido.estado != "pendiente"))
    if res_p.scalars().first():
        raise AppError(400, "GRUPO_CON_PARTIDOS", "El grupo tiene partidos en juego o finalizados", {"grupo": grupo.nombre})
    await db.execute(delete(Partido).where(Partido.grupo_id == grupo_id))
    res_eq = await db.execute(select(Equipo).where(Equipo.grupo_id == grupo_id))
    for eq in res_eq.scalars().all():
        eq.grupo_id = None
    await db.delete(grupo)
    await db.flush()

async def borrar_partidos_fase_grupos(db: AsyncSession, categoria_id: str) -> int:
    """Elimina partidos pendientes de la fase de grupos. Bloqueado si hay jugados/finalizados."""
    res = await db.execute(select(Partido).where(Partido.categoria_id == categoria_id, Partido.fase == "grupos"))
    todos = list(res.scalars().all())
    jugados = sum(1 for p in todos if p.estado != "pendiente")
    if jugados:
        raise AppError(409, "FASE_CON_RESULTADOS", f"No se puede borrar: hay {jugados} partido(s) jugados. Elimine partidos individuales si es necesario", {"jugados": jugados})
    ids = [p.id for p in todos]
    if ids:
        await db.execute(delete(Partido).where(Partido.id.in_(ids)))
        await db.flush()
    return len(ids)

async def borrar_partidos_bracket(db: AsyncSession, categoria_id: str) -> int:
    """Elimina partidos pendientes del bracket. Bloqueado si hay jugados/finalizados."""
    res = await db.execute(select(Partido).where(Partido.categoria_id == categoria_id, Partido.fase != "grupos"))
    todos = list(res.scalars().all())
    jugados = sum(1 for p in todos if p.estado != "pendiente")
    if jugados:
        raise AppError(409, "BRACKET_CON_RESULTADOS", f"No se puede borrar: hay {jugados} partido(s) jugados. Elimine partidos individuales si es necesario", {"jugados": jugados})
    ids = [p.id for p in todos]
    if ids:
        await db.execute(delete(Partido).where(Partido.id.in_(ids)))
        await db.flush()
    return len(ids)

async def limpiar_resultados_fase_grupos(db: AsyncSession, categoria_id: str) -> int:
    """Borra sets, eventos y estados de los partidos de grupos, conservando
    la programación (fecha, cancha, árbitro, grupo y duplas). También elimina
    cruces duplicados pendientes que hayan quedado de sincronizaciones."""
    res = await db.execute(select(Partido).where(Partido.categoria_id == categoria_id, Partido.fase == "grupos"))
    partidos = list(res.scalars().all())
    if not partidos:
        return 0
    ids = [p.id for p in partidos]
    await db.execute(delete(SetPartido).where(SetPartido.partido_id.in_(ids)))
    await db.execute(delete(PartidoEvento).where(PartidoEvento.partido_id.in_(ids)))
    limpiados = 0
    for p in partidos:
        if p.estado != "pendiente" or p.ganador_id:
            limpiados += 1
        p.estado = "pendiente"
        p.ganador_id = None
        p.sorteo_ganador_id = None
        p.saque_equipo_id = None
        p.saque_atleta_id = None
        p.iniciado_en = None
        p.iniciado_por = None
        p.finalizado_en = None
        p.tarjetas_amarillas_local = 0
        p.tarjetas_rojas_local = 0
        p.tarjetas_amarillas_visit = 0
        p.tarjetas_rojas_visit = 0
    await db.flush()
    await _deduplicar_partidos_grupo(db, partidos)
    await db.flush()
    await _sync_estado_torneo(db, categoria_id, force=True)
    return limpiados


async def sincronizar_categoria(db: AsyncSession, categoria_id: str) -> dict:
    """Sincronización incremental de la fase de grupos: elimina solo pendientes
    obsoletos (duplas retiradas/movidas) y crea solo los pares faltantes.
    Nunca toca partidos en juego o finalizados. Devuelve contadores reales."""
    res = await db.execute(select(Categoria).where(Categoria.id == categoria_id))
    cat = res.scalar_one_or_none()
    if not cat:
        raise NotFound("CATEGORIA_NOT_FOUND", "Categoria no existe", {"id": categoria_id})
    res = await db.execute(select(Grupo).where(Grupo.categoria_id == categoria_id).order_by(Grupo.orden))
    grupos = list(res.scalars().all())
    res = await db.execute(select(Equipo).where(Equipo.categoria_id == categoria_id))
    equipos = list(res.scalars().all())
    aprobados = {e.id: e for e in equipos if e.estado == "aprobado"}
    grupo_de = {e.id: e.grupo_id for e in aprobados.values()}

    duplas_nuevas: set = set()
    duplas_retiradas: set = set()
    duplas_actualizadas: set = set()
    partidos_nuevos = 0
    partidos_eliminados = 0
    partidos_actualizados = 0

    if cat.formato in ("grupos", "round_robin"):
        res = await db.execute(select(Partido).where(
            Partido.categoria_id == categoria_id,
            Partido.fase == "grupos",
            Partido.estado == "pendiente",
        ))
        pendientes = list(res.scalars().all())
        for p in pendientes:
            l_ok = p.equipo_local_id in aprobados
            v_ok = p.equipo_visit_id in aprobados
            if not l_ok or not v_ok:
                # participante retirado/eliminado o ya no aprobado
                fuera = {p.equipo_local_id, p.equipo_visit_id} - set(aprobados)
                duplas_retiradas.update(x for x in fuera if x)
                await db.delete(p)
                partidos_eliminados += 1
            elif grupo_de.get(p.equipo_local_id) != p.grupo_id or grupo_de.get(p.equipo_visit_id) != p.grupo_id:
                # dupla movida de grupo: el partido quedó en el grupo viejo
                duplas_actualizadas.update([p.equipo_local_id, p.equipo_visit_id])
                await db.delete(p)
                partidos_eliminados += 1
        await db.flush()
        res = await db.execute(select(Partido).where(
            Partido.categoria_id == categoria_id,
            Partido.fase == "grupos",
        ))
        partidos_eliminados += await _deduplicar_partidos_grupo(db, list(res.scalars().all()))
        await db.flush()
        # crear pares faltantes por grupo
        for grupo in grupos:
            en_grupo = [e for e in aprobados.values() if e.grupo_id == grupo.id]
            res = await db.execute(select(Partido).where(
                Partido.categoria_id == categoria_id,
                Partido.grupo_id == grupo.id,
                Partido.fase == "grupos",
            ))
            pares_ok = set()
            for p in res.scalars().all():
                if p.equipo_local_id and p.equipo_visit_id:
                    pares_ok.add(tuple(sorted((p.equipo_local_id, p.equipo_visit_id))))
            for a, b in itertools.combinations(en_grupo, 2):
                if tuple(sorted((a.id, b.id))) not in pares_ok:
                    db.add(Partido(categoria_id=categoria_id, grupo_id=grupo.id, fase="grupos", equipo_local_id=a.id, equipo_visit_id=b.id, estado="pendiente", bracket_tipo="general"))
                    partidos_nuevos += 1
                    duplas_nuevas.update([a.id, b.id])
        await db.flush()
    return {
        "duplas_actualizadas": len(duplas_actualizadas),
        "duplas_nuevas": len(duplas_nuevas),
        "duplas_retiradas": len(duplas_retiradas),
        "partidos_actualizados": partidos_actualizados,
        "partidos_nuevos": partidos_nuevos,
        "partidos_eliminados": partidos_eliminados,
    }

async def generar_bracket_desde_ranking(db: AsyncSession, categoria_id: str, confirmar: bool = False, emparejamiento: str = None) -> tuple:
    res = await db.execute(select(Categoria).where(Categoria.id == categoria_id))
    cat = res.scalar_one_or_none()
    if not cat:
        raise NotFound("CATEGORIA_NOT_FOUND", "Categoria no existe", {"id": categoria_id})

    clasificacion = getattr(cat, "clasificacion", "grupos") or "grupos"
    clasificados = []
    cupo = getattr(cat, "clasificados", None)

    # Evita generaciones simultáneas de la misma categoría (doble click, dos
    # pestañas). El lock se libera al terminar la transacción.
    try:
        lock = await db.execute(text("SELECT pg_try_advisory_xact_lock(hashtext(:cid))"), {"cid": categoria_id})
        if lock.scalar() is False:
            raise AppError(409, "BRACKET_EN_PROCESO", "El bracket de esta categoría se está generando en este momento")
    except AppError:
        raise
    except Exception:
        pass

    from app.rankings.engine import compute_general_rankings, compute_group_rankings
    res = await db.execute(select(Equipo).where(Equipo.categoria_id == categoria_id, Equipo.estado == "aprobado"))
    equipos_por_id = {str(e.id): e for e in res.scalars().all()}

    if clasificacion == "ranking_general":
        # Motor dinámico: usa los criterios configurados en el torneo.
        rows = await compute_general_rankings(db, categoria_id)
        clasificados = [equipos_por_id[r["equipo_id"]] for r in rows if r["equipo_id"] in equipos_por_id]
        if cupo and cupo > 0:
            clasificados = clasificados[:cupo]
    else:
        # Clasificación por grupos: los avance_x_grupo primeros de cada grupo
        # según el motor dinámico del torneo.
        res = await db.execute(select(Grupo).where(Grupo.categoria_id == categoria_id).order_by(Grupo.orden))
        grupos = res.scalars().all()
        if not grupos:
            raise AppError(400, "SIN_GRUPOS", "No hay grupos en la categoria")
        rows = await compute_group_rankings(db, categoria_id)
        por_grupo: dict[str, list] = {}
        for r in rows:
            por_grupo.setdefault(r["grupo_id"], []).append(r)
        for grupo in grupos:
            for r in por_grupo.get(str(grupo.id), [])[: cat.avance_x_grupo]:
                eq = equipos_por_id.get(r["equipo_id"])
                if eq:
                    clasificados.append(eq)

    if len(clasificados) < 2:
        raise AppError(400, "CLASIFICADOS_INSUFICIENTES", "Se necesitan al menos 2 clasificados", {"count": len(clasificados)})

    efectivo_bracket = getattr(cat, "bracket_tipo", "general") or "general"
    emp = emparejamiento or getattr(cat, "criterio_emparejamiento", None) or "directo"
    if emp not in ("directo", "ladder"):
        emp = "directo"

    # Cualquier llave con resultado, inicio o eventos impide regenerar de forma
    # destructiva. En ranking_general se repara la siembra conservando resultados.
    res = await db.execute(select(Partido).where(Partido.categoria_id == categoria_id, Partido.fase.in_(FASES_ELIMINATORIA)))
    elim_previos = list(res.scalars().all())
    pendientes_previos = sum(1 for p in elim_previos if p.estado == "pendiente")
    con_resultado = [p for p in elim_previos if _es_partido_con_historial(p)]
    if con_resultado:
        if clasificacion != "ranking_general":
            raise AppError(409, "BRACKET_CON_RESULTADOS", "El bracket ya tiene partidos jugados o iniciados; no se regenera para no perder resultados", {"con_resultado": len(con_resultado), "pendientes": pendientes_previos})
        if not confirmar:
            raise AppError(409, "BRACKET_EN_CURSO", "El bracket ya tiene partidos jugados. Confirme para reparar la siembra sin borrar resultados", {"con_resultado": len(con_resultado), "pendientes": pendientes_previos})
        reparacion = await _reparar_bracket_oficial(db, cat, clasificados)
        await db.flush()
        return [], pendientes_previos, reparacion
    if pendientes_previos and not confirmar:
        raise AppError(409, "BRACKET_YA_GENERADO", "El bracket ya fue generado. Confirme para regenerarlo (se eliminan solo llaves pendientes)", {"pendientes": pendientes_previos})
# Borrar llaves pendientes previas para regenerar desde cero.
    await db.execute(delete(Partido).where(Partido.categoria_id == categoria_id, Partido.fase.in_(FASES_ELIMINATORIA), Partido.estado == "pendiente"))
    await db.flush()

    partidos_creados: list[Partido] = []

    async def _crear_ladder_para(eqs, btype):
        B = _siguiente_pot2(len(eqs))
        seats = _seats_por_seed(B)
        slots = [None] * B
        for idx, team in enumerate(eqs):
            pos = seats[idx] - 1
            if 0 <= pos < B:
                slots[pos] = team.id
        await _armar_ladder(db, categoria_id, slots, btype, partidos_creados)

    async def _crear_directo_para(eqs, btype):
        # Emparejamiento directo por reglamento: 1vN, 2vN-1, ... con byes si no es potencia de 2.
        n = len(eqs)
        B = _siguiente_pot2(n)
        slots: list = [None] * B
        for i in range(n // 2):
            slots[2 * i] = eqs[i].id
            slots[2 * i + 1] = eqs[n - 1 - i].id
        if n % 2 == 1:
            slots[n - 1] = eqs[n - 1].id
        await _armar_ladder(db, categoria_id, slots, btype, partidos_creados)

    async def _crear_oficial_para(eqs, btype):
        # Siembra oficial: 1v16, 8v9, 5v12, 13v4, 2v15, 7v10, 6v11, 14v3.
        # Los seeds sin dupla quedan como BYE y avanzan directo.
        n = len(eqs)
        B = _siguiente_pot2(n)
        slots = [None] * B
        for pos, seed in enumerate(_orden_siembra(B)):
            if seed <= n:
                slots[pos] = eqs[seed - 1].id
        await _armar_ladder(db, categoria_id, slots, btype, partidos_creados)

    crear = _crear_oficial_para if clasificacion == "ranking_general" else (_crear_directo_para if emp == "directo" else _crear_ladder_para)
    if efectivo_bracket == "diamante_oro":
        mid = (len(clasificados) + 1) // 2
        await crear(clasificados[:mid], "diamante")
        await crear(clasificados[mid:], "oro")
    elif efectivo_bracket == "diamante":
        await crear(clasificados[:(len(clasificados) + 1) // 2], "diamante")
    elif efectivo_bracket == "oro":
        await crear(clasificados[(len(clasificados) + 1) // 2 :], "oro")
    else:
        await crear(clasificados, "general")

    await db.flush()
    await _guardar_snapshot(db, categoria_id, cat, clasificados, "oficial" if clasificacion == "ranking_general" else emp, partidos_creados)
    return partidos_creados, pendientes_previos, None

def _es_partido_con_historial(p: Partido) -> bool:
    return p.estado != "pendiente" or p.iniciado_en is not None or p.finalizado_en is not None


async def _reparar_bracket_oficial(db: AsyncSession, cat, clasificados_fallback: list) -> dict:
    """Realinea un bracket ya jugado a la siembra oficial sin borrar resultados.

    La fuente de seeds es la última clasificación congelada (la misma que usó
    la generación original, antes de que el ranking general sumara las llaves
    eliminatorias). Solo remapea posiciones de la primera ronda y reconstruye
    las rondas que siguen pendientes; jamás toca sets, eventos ni ganadores.
    """
    from sqlalchemy import text as _text
    cid = cat.id
    filas = None
    try:
        r = await db.execute(_text("SELECT filas FROM clasificacion_congelada WHERE categoria_id = CAST(:cid AS UUID) ORDER BY creada_en DESC LIMIT 1"), {"cid": cid})
        row = r.mappings().first()
        if row and row["filas"]:
            filas = row["filas"]
    except Exception:
        filas = None
    if filas:
        teams = [str(x.get("equipo_id")) for x in sorted(filas, key=lambda x: x.get("posicion") or 0) if x.get("equipo_id")]
    else:
        # Sin la clasificación congelada no hay forma fiable de recuperar la
        # siembra original: el ranking actual ya incluye las llaves jugadas.
        raise AppError(409, "BRACKET_SIN_SIEMBRA", "No hay clasificación congelada para realinear el bracket sin alterar resultados")
    if len(teams) < 2:
        raise AppError(409, "BRACKET_SIN_SIEMBRA", "No hay clasificación congelada suficiente para reparar el bracket")

    res = await db.execute(select(Partido).where(Partido.categoria_id == cid, Partido.fase.in_(FASES_ELIMINATORIA)))
    elim = list(res.scalars().all())
    tipos = sorted({p.bracket_tipo for p in elim if p.fase != "tercer_puesto"})

    btype_cat = getattr(cat, "bracket_tipo", "general") or "general"
    if btype_cat == "diamante_oro":
        mid = (len(teams) + 1) // 2
        subsets = {"diamante": teams[:mid], "oro": teams[mid:]}
    elif btype_cat == "diamante":
        subsets = {"diamante": teams[:(len(teams) + 1) // 2]}
    elif btype_cat == "oro":
        subsets = {"oro": teams[(len(teams) + 1) // 2:]}
    else:
        subsets = {"general": teams}

    remapeados = 0
    reconstruidos = 0
    for btype in tipos:
        subset = subsets.get(btype) or teams
        n = len(subset)
        if n < 2:
            continue
        B = _siguiente_pot2(n)
        slots = [subset[seed - 1] if seed <= n else None for seed in _orden_siembra(B)]
        partidos_tipo = [p for p in elim if p.bracket_tipo == btype and p.fase != "tercer_puesto"]
        primera = _fase_de_llaves(B // 2)
        objetivo = {}
        for i in range(B // 2):
            a, b = slots[2 * i], slots[2 * i + 1]
            if a and b:
                objetivo[frozenset((a, b))] = i
        usados: dict[int, Partido] = {}
        sobrantes = []
        for p in [x for x in partidos_tipo if x.fase == primera]:
            key = frozenset(x for x in (p.equipo_local_id, p.equipo_visit_id) if x)
            idx = objetivo.get(key)
            if idx is None or idx in usados:
                sobrantes.append(p)
                continue
            usados[idx] = p
            if p.llave != idx:
                remapeados += 1
            if _es_partido_con_historial(p):
                # Solo cambia la posición en el cuadro; sets y ganador intactos.
                p.llave = idx
            else:
                p.llave = idx
                p.equipo_local_id = slots[2 * idx]
                p.equipo_visit_id = slots[2 * idx + 1]
        for p in sobrantes:
            if _es_partido_con_historial(p):
                raise AppError(409, "BRACKET_REPARACION_CONFLICTO", "No se puede realinear una llave jugada que no coincide con la siembra oficial", {"partido_id": p.id, "fase": p.fase, "llave": p.llave})
            await db.delete(p)
        for i in range(B // 2):
            if i in usados:
                continue
            a, b = slots[2 * i], slots[2 * i + 1]
            if a and b:
                np = Partido(categoria_id=cid, fase=primera, llave=i, equipo_local_id=a, equipo_visit_id=b, estado="pendiente", bracket_tipo=btype)
                db.add(np)
                usados[i] = np
                partidos_tipo.append(np)
                reconstruidos += 1
        cur = []
        for i in range(B // 2):
            a, b = slots[2 * i], slots[2 * i + 1]
            p = usados.get(i)
            if p is not None and p.estado == "finalizado" and p.ganador_id:
                cur.append(p.ganador_id)
            elif a and b:
                cur.append(None)
            else:
                cur.append(a or b)

        while len(cur) > 1:
            m = len(cur) // 2
            fase = _fase_de_llaves(m)
            expected = [(cur[2 * j], cur[2 * j + 1]) for j in range(m)]
            existentes = [p for p in partidos_tipo if p.fase == fase]
            usados_ronda: set[int] = set()
            siguiente = []
            for j, (a, b) in enumerate(expected):
                cand = None
                for p in existentes:
                    if id(p) in usados_ronda:
                        continue
                    actual = frozenset(x for x in (p.equipo_local_id, p.equipo_visit_id) if x)
                    esperado = frozenset(x for x in (a, b) if x)
                    if esperado and actual == esperado:
                        cand = p
                        break
                if cand is None:
                    for p in existentes:
                        if id(p) in usados_ronda:
                            continue
                        if (p.llave or 0) == j:
                            cand = p
                            break
                if cand is not None:
                    usados_ronda.add(id(cand))
                    if _es_partido_con_historial(cand):
                        actual = frozenset(x for x in (cand.equipo_local_id, cand.equipo_visit_id) if x)
                        esperado = frozenset(x for x in (a, b) if x)
                        if esperado and actual != esperado:
                            raise AppError(409, "BRACKET_REPARACION_CONFLICTO", "Una llave jugada no coincide con la siembra oficial", {"partido_id": cand.id, "fase": cand.fase, "llave": cand.llave})
                    else:
                        cand.equipo_local_id = a
                        cand.equipo_visit_id = b
                        cand.llave = j
                    if cand.estado == "finalizado" and cand.ganador_id:
                        siguiente.append(cand.ganador_id)
                    else:
                        # Un partido pendiente no adelanta a nadie a la
                        # siguiente ronda, aunque ya tenga un participante.
                        siguiente.append(None)
                elif a or b:
                    np = Partido(categoria_id=cid, fase=fase, llave=j, equipo_local_id=a, equipo_visit_id=b, estado="pendiente", bracket_tipo=btype)
                    db.add(np)
                    partidos_tipo.append(np)
                    siguiente.append(None)
                    reconstruidos += 1
                else:
                    siguiente.append(None)
            for p in existentes:
                if id(p) in usados_ronda:
                    continue
                if _es_partido_con_historial(p):
                    raise AppError(409, "BRACKET_REPARACION_CONFLICTO", "Hay una llave jugada fuera de la siembra oficial", {"partido_id": p.id, "fase": p.fase, "llave": p.llave})
                await db.delete(p)
            cur = siguiente
    return {"remapeados": remapeados, "reconstruidos": reconstruidos}


async def _guardar_snapshot(db: AsyncSession, categoria_id: str, cat, clasificados: list, emparejamiento: str, partidos: list) -> None:
    """Congela la clasificación usada al avanzar. Nunca falla el avanzar (tabla opcional)."""
    try:
        from sqlalchemy import text as _text
        import json as _json
        def _sid(v):
            return str(v) if v is not None else None
        filas = [{"posicion": i + 1, "equipo_id": _sid(getattr(e, "id", None)), "nombre": getattr(e, "nombre", "")} for i, e in enumerate(clasificados)]
        bracket = [{"id": _sid(getattr(p, "id", None)), "fase": getattr(p, "fase", None), "llave": getattr(p, "llave", None),
                    "local": _sid(getattr(p, "equipo_local_id", None)), "visit": _sid(getattr(p, "equipo_visit_id", None))} for p in partidos]
        await db.execute(_text("INSERT INTO clasificacion_congelada (categoria_id, criterio, clasificados, emparejamiento, filas, bracket) VALUES (:cid, :crit, :cupo, :emp, CAST(:filas AS JSONB), CAST(:bracket AS JSONB))"),
                         {"cid": categoria_id, "crit": getattr(cat, "criterio_clasif", None) or "PG>CS>CP>JL",
                          "cupo": getattr(cat, "clasificados", None), "emp": emparejamiento,
                          "filas": _json.dumps(filas), "bracket": _json.dumps(bracket)})
        await db.flush()
        # Best-effort: si la migración 019 no está aplicada no debe bloquear el avanzar.
        res_t = await db.execute(_text("SELECT r.torneo_id FROM ramas r JOIN categorias c ON c.rama_id = r.id WHERE c.id = :cid"), {"cid": categoria_id})
        torneo_id = res_t.scalar_one_or_none()
        if torneo_id:
            from app.rankings.service import registrar_historial_clasificacion
            await registrar_historial_clasificacion(db, str(torneo_id))
    except Exception:
        pass

async def _armar_ladder(db, categoria_id, slots, btype, partidos_creados):
    """Construye la escala completa: la llave j de una fase alimenta la llave j//2
    de la siguiente (local si j par, visitante si j impar). Los byes de la ronda
    inicial avanzan directo y los partidos sin participantes conocidos se crean
    sobre la marcha cuando completa (final y 3er puesto nacen vacíos)."""
    from app.partidos.models import Partido as _P
    res = await db.execute(
        select(_P).where(
            _P.categoria_id == categoria_id,
            _P.fase.in_(FASES_ELIMINATORIA),
            _P.estado == "finalizado",
        )
    )
    finalizados = {(p.fase, p.llave, p.bracket_tipo) for p in res.scalars().all()}
    B = len(slots)
    niveles = B.bit_length() - 1
    cur = slots
    for level in range(niveles):
        m = B >> (level + 1)
        nxt = [None] * m
        fase = _fase_de_llaves(m)
        for j in range(m):
            a = cur[2 * j]
            b = cur[2 * j + 1]
            if (fase, j, btype) in finalizados:
                continue
            if a is not None and b is not None:
                p = Partido(categoria_id=categoria_id, fase=fase, llave=j, equipo_local_id=a, equipo_visit_id=b, estado="pendiente", bracket_tipo=btype)
                db.add(p)
                partidos_creados.append(p)
            elif a is None and b is None:
                continue
            elif level == 0:
                # bye en la ronda inicial: el clasificado pasa directo a la siguiente ronda
                nxt[j] = a if a is not None else b
            else:
                # nivel interno con un solo lado conocido: crea la llave, el ganador de la rama contraria la completa
                p = Partido(categoria_id=categoria_id, fase=fase, llave=j, equipo_local_id=a, equipo_visit_id=b, estado="pendiente", bracket_tipo=btype)
                db.add(p)
                partidos_creados.append(p)
        cur = nxt

async def _avanzar_ganador(db: AsyncSession, partido: Partido):
    """Auto-avance: al finalizar un partido de eliminación directa, el ganador
    ocupa el asiento libre de la llave siguiente (llave j -> llave j//2, local
    si j es par, visitante si es impar). Los perdedores de las semis van al 3er
    puesto."""
    if not partido.ganador_id or partido.estado != "finalizado":
        return
    if partido.fase not in NEXT_FASE or NEXT_FASE[partido.fase] is None:
        return
    llave = partido.llave or 0

    if partido.fase == "semi":
        if llave not in (0, 1):
            return
        res_cat = await db.execute(select(Categoria).where(Categoria.id == partido.categoria_id))
        cat_t = res_cat.scalar_one_or_none()
        if getattr(cat_t, "cuadro_perdedores", False):
            res = await db.execute(
                select(Partido).where(
                    Partido.categoria_id == partido.categoria_id,
                    Partido.fase == "semi",
                    Partido.llave == (1 - llave),
                )
            )
            gemela = res.scalar_one_or_none()
            # solo tiene sentido el 3er puesto si la semi gemela es un partido real
            if gemela and gemela.equipo_local_id and gemela.equipo_visit_id:
                perdedor = partido.equipo_visit_id if partido.ganador_id == partido.equipo_local_id else partido.equipo_local_id
                res2 = await db.execute(
                    select(Partido).where(
                        Partido.categoria_id == partido.categoria_id,
                        Partido.fase == "tercer_puesto",
                        Partido.bracket_tipo == partido.bracket_tipo,
                    )
                )
                tercer = res2.scalars().first()
                if not tercer:
                    tercer = Partido(categoria_id=partido.categoria_id, fase="tercer_puesto", llave=0, equipo_local_id=None, equipo_visit_id=None, estado="pendiente", bracket_tipo=partido.bracket_tipo)
                    db.add(tercer)
                if llave % 2 == 0:
                    if tercer.equipo_local_id is None:
                        tercer.equipo_local_id = perdedor
                else:
                    if tercer.equipo_visit_id is None:
                        tercer.equipo_visit_id = perdedor
                await db.flush()
        # El ganador de la semi siempre debe avanzar a la final.

    next_fase = NEXT_FASE[partido.fase]
    next_llave = llave // 2
    res = await db.execute(
        select(Partido).where(
            Partido.categoria_id == partido.categoria_id,
            Partido.fase == next_fase,
            Partido.llave == next_llave,
            Partido.bracket_tipo == partido.bracket_tipo,
        )
    )
    siguiente = res.scalar_one_or_none()
    if not siguiente:
        siguiente = Partido(categoria_id=partido.categoria_id, fase=next_fase, llave=next_llave, equipo_local_id=None, equipo_visit_id=None, estado="pendiente", bracket_tipo=partido.bracket_tipo)
        db.add(siguiente)
    if llave % 2 == 0:
        if siguiente.equipo_local_id is None:
            siguiente.equipo_local_id = partido.ganador_id
    else:
        if siguiente.equipo_visit_id is None:
            siguiente.equipo_visit_id = partido.ganador_id
    await db.flush()

async def programar_partido(db: AsyncSession, partido_id: str, cancha: str = None, fecha_hora=None, is_organizador: bool = False) -> Partido:
    from uuid import UUID as _UUID
    try:
        _UUID(partido_id)
    except ValueError:
        raise BadRequest("INVALID_UUID", "UUID inválido")
    res = await db.execute(select(Partido).where(Partido.id == partido_id))
    partido = res.scalar_one_or_none()
    if not partido:
        raise NotFound("PARTIDO_NOT_FOUND", "Partido no existe", {"id": partido_id})
    if partido.estado == "finalizado" and not is_organizador:
        raise AppError(400, "PARTIDO_YA_FINALIZADO", "No se puede reprogramar un partido finalizado - solo organizador")
    if cancha is not None and len(cancha) > 50:
        raise AppError(400, "CANCHA_TOO_LONG", "Cancha máx 50 caracteres")
    if getattr(partido, "resultado_tipo", None) == "cancelado":
        raise AppError(400, "PARTIDO_CANCELADO", "No se puede reprogramar un partido cancelado")
    antes = {"cancha": partido.cancha, "fecha_hora": partido.fecha_hora,
             "arbitro_id": partido.arbitro_id, "equipo_local_id": partido.equipo_local_id,
             "equipo_visit_id": partido.equipo_visit_id}
    if cancha is not None:
        partido.cancha = cancha
    if fecha_hora is not None:
        partido.fecha_hora = fecha_hora
    await db.flush()
    await _emitir_cambio_partido(db, partido, antes)
    # Notificaciones Telegram (no bloquea el flujo si falla).
    try:
        from app.notificaciones.telegram_service import programar_avisos_para_partido, cancelar_avisos_partido
        await cancelar_avisos_partido(db, partido_id)
        await programar_avisos_para_partido(db, partido_id)
    except Exception:
        pass
    return partido


    return partido


async def _emitir_cambio_partido(db, partido, antes: dict = None, cambios: dict = None,
                                 detalle: dict = None, forzar_evento: str = None) -> None:
    """Notificación best-effort; nunca altera el resultado de la operación."""
    try:
        from app.notificaciones.service import (
            contexto_partido, notificar_partido, calcular_cambios,
        )
        ctx = await contexto_partido(db, partido)
        if not ctx.get("partido_id"):
            return
        if cambios is None:
            cambios = {} if antes is None else calcular_cambios(antes, ctx["campos"])
        if not cambios and not forzar_evento:
            return
        if forzar_evento:
            evento = forzar_evento
        elif antes is not None and (antes.get("cancha") or antes.get("fecha_hora")):
            evento = "match.updated"
        else:
            evento = "match.scheduled"
        await notificar_partido(ctx, evento, cambios, detalle)
    except Exception:
        import logging
        logging.getLogger("servetrack.notificaciones").warning(
            "notificación de partido no emitida partido=%s", getattr(partido, "id", None), exc_info=True
        )


async def _upsert_sets(db: AsyncSession, partido: Partido, sets: list, user_id: str | None = None) -> None:
    """Guarda los sets sin borrar la fila y audita cada modificación (MÓDULO 2)."""
    from app.shared.audit import registrar_auditoria
    for s in sets:
        ganador = partido.equipo_local_id if s["pts_local"] > s["pts_visitante"] else partido.equipo_visit_id
        res3 = await db.execute(select(SetPartido).where(SetPartido.partido_id == partido.id, SetPartido.numero_set == s["numero_set"]))
        existing = res3.scalar_one_or_none()
        if existing:
            antes = {"pts_local": existing.pts_local, "pts_visitante": existing.pts_visitante}
            if antes["pts_local"] == s["pts_local"] and antes["pts_visitante"] == s["pts_visitante"]:
                continue
            existing.pts_local = s["pts_local"]
            existing.pts_visitante = s["pts_visitante"]
            existing.ganador_id = ganador
            existing.duracion_min = s.get("duracion_min")
            await registrar_auditoria(db, user_id, "UPDATE", "set_partido", str(existing.id), {
                "partido_id": str(partido.id),
                "numero_set": s["numero_set"],
                "antes": antes,
                "despues": {"pts_local": s["pts_local"], "pts_visitante": s["pts_visitante"]},
            })
        else:
            sp = SetPartido(partido_id=partido.id, numero_set=s["numero_set"], pts_local=s["pts_local"], pts_visitante=s["pts_visitante"], ganador_id=ganador, duracion_min=s.get("duracion_min"))
            db.add(sp)


async def registrar_resultado(db: AsyncSession, partido_id: str, sets: list, is_organizador: bool = False, tarjetas: dict = None, user_id: str | None = None) -> Partido:
    res = await db.execute(select(Partido).where(Partido.id == partido_id))
    partido = res.scalar_one_or_none()
    if not partido:
        raise NotFound("PARTIDO_NOT_FOUND", "Partido no existe", {"id": partido_id})
    if partido.estado == "finalizado" and not is_organizador:
        raise AppError(400, "PARTIDO_YA_FINALIZADO", "Partido ya finalizado - solo organizador puede editar")

    tarjetas = tarjetas or {}
    if tarjetas:
        for k in ["tarjetas_amarillas_local", "tarjetas_rojas_local", "tarjetas_amarillas_visit", "tarjetas_rojas_visit"]:
            setattr(partido, k, max(0, int(tarjetas.get(k, 0))))

    res2 = await db.execute(select(Categoria).where(Categoria.id == partido.categoria_id))
    cat = res2.scalar_one_or_none()
    if not cat:
        raise NotFound("CATEGORIA_NOT_FOUND", "Categoria no encontrada")

    # 2-set: resultado abierto; solo se valida empate y, si la categoría lo exige, ventaja de 2.
    # No se limita el marcador al puntos_x_set: se pueden registrar 21-19, 25-23, 15-14, etc.
    _rg2 = reglas_partido(cat)
    if _rg2["sets_x_partido"] == 2:
        if len(sets) != 2:
            raise AppError(400, "SETS_INVALIDOS", "Formato 2 sets requiere exactamente 2 sets")
        numeros = [s["numero_set"] for s in sets]
        if sorted(numeros) != [1, 2]:
            raise AppError(400, "NUMERO_SET_INVALIDO", "Sets deben ser 1 y 2")
        requiere2 = _rg2["dif2"]
        for s in sets:
            w = max(s["pts_local"], s["pts_visitante"])
            l = min(s["pts_local"], s["pts_visitante"])
            if s["pts_local"] == s["pts_visitante"]:
                raise AppError(400, "SET_EMPATE", "Set no puede empatar")
            if requiere2 and w - l < 2:
                raise AppError(400, "PTS_DIFERENCIA", f"Set {s['numero_set']} requiere ventaja de 2 puntos ({w}-{l} no es válido)")
        # Upsert (no borra historial). Audita solo cambios sobre sets ya existentes.
        await _upsert_sets(db, partido, sets, user_id)
        wins_local = sum(1 for s in sets if s["pts_local"] > s["pts_visitante"])
        wins_visit = 2 - wins_local
        total_local = sum(s["pts_local"] for s in sets)
        total_visit = sum(s["pts_visitante"] for s in sets)
        if wins_local == 2:
            partido.ganador_id = partido.equipo_local_id
        elif wins_visit == 2:
            partido.ganador_id = partido.equipo_visit_id
        elif wins_local == 1 and wins_visit == 1:
            if total_local > total_visit:
                partido.ganador_id = partido.equipo_local_id
            elif total_visit > total_local:
                partido.ganador_id = partido.equipo_visit_id
            else:
                # punto de oro / empate: sin ganador, ambos 2 pts
                partido.ganador_id = None
        else:
            raise AppError(400, "SETS_INVALIDOS", "Estado inválido para 2 sets")
        partido.estado = "finalizado"
        await db.flush()
        await _avanzar_ganador(db, partido)
        return partido

    sets_needed = (cat.sets_x_partido // 2) + 1

    # Validate number of sets
    if len(sets) < sets_needed:
        raise AppError(400, "SETS_INSUFICIENTES", f"Se necesitan al menos {sets_needed} sets para determinar ganador")

    # Validate sequential numbering and no duplicates
    numeros = [s["numero_set"] for s in sets]
    if sorted(numeros) != list(range(1, len(sets) + 1)):
        raise AppError(400, "NUMERO_SET_INVALIDO", "Los sets deben ser numerados secuencialmente desde 1")

    # Validate pts según reglas (tie-break configurable, alargue sin tope)
    _rgv = reglas_partido(cat)
    def _puntos_requeridos(num_set: int) -> int:
        if _rgv["sets_x_partido"] in (3, 5) and num_set == _rgv["sets_x_partido"]:
            return _rgv["tiebreak_pts"] if _rgv["tiebreak_on"] else _rgv["puntos_set"]
        return _rgv["puntos_set"]
    for s in sets:
        req = _puntos_requeridos(s["numero_set"])
        winner_pts = max(s["pts_local"], s["pts_visitante"])
        loser_pts = min(s["pts_local"], s["pts_visitante"])
        if s["pts_local"] == s["pts_visitante"]:
            raise AppError(400, "SET_EMPATE", "Set no puede empatar")
        # con alargue: mínimo req puntos y ventaja de 2, sin límite máximo
        if _rgv["dif2"]:
            if winner_pts < req or winner_pts - loser_pts < 2:
                raise AppError(400, "PTS_DIFERENCIA", f"Set {s['numero_set']}: se gana con mínimo {req} y ventaja de 2 (alargue sin límite)")
        elif winner_pts < req:
            raise AppError(400, "PTS_TOPE", f"Set {s['numero_set']}: ganador debe llegar mínimo a {req}")

    # Upsert sets (don't delete history)
    await _upsert_sets(db, partido, sets, user_id)

    # Determine match winner
    wins_local = sum(1 for s in sets if s["pts_local"] > s["pts_visitante"])
    wins_visit = len(sets) - wins_local

    if wins_local >= sets_needed:
        partido.ganador_id = partido.equipo_local_id
    elif wins_visit >= sets_needed:
        partido.ganador_id = partido.equipo_visit_id
    else:
        raise AppError(400, "SETS_INSUFICIENTES", f"Se necesitan {sets_needed} sets ganados", {"wins_local": wins_local, "wins_visit": wins_visit})

    partido.estado = "finalizado"
    await db.flush()
    await _avanzar_ganador(db, partido)
    await _sync_estado_torneo(db, partido.categoria_id)
    return partido

async def list_mis_partidos(db: AsyncSession, user_id: str):
    from app.torneos.models import Categoria, Rama, Torneo
    from app.equipos.models import Equipo
    res = await db.execute(
        select(Partido, Torneo.nombre, Categoria.nombre, Rama.tipo)
        .join(Categoria, Partido.categoria_id == Categoria.id)
        .join(Rama, Categoria.rama_id == Rama.id)
        .join(Torneo, Rama.torneo_id == Torneo.id)
        .where(Partido.arbitro_id == str(user_id))
        .order_by(Partido.fecha_hora.asc().nulls_last(), Partido.fase)
    )
    out = []
    for p, t_nom, c_nom, r_tipo in res.all():
        out.append({"id": p.id, "torneo_id": None, "torneo_nombre": t_nom, "rama_tipo": r_tipo,
                    "categoria_id": p.categoria_id, "categoria_nombre": c_nom, "grupo_id": p.grupo_id,
                    "fase": p.fase, "llave": p.llave or 0, "local": p.equipo_local_id, "visit": p.equipo_visit_id,
                    "cancha": p.cancha, "fecha_hora": p.fecha_hora.isoformat() if p.fecha_hora else None,
                    "estado": p.estado, "ganador_id": p.ganador_id, "bracket_tipo": p.bracket_tipo})
    if out:
        eids = {x for p in out for x in (p["local"], p["visit"]) if x}
        res2 = await db.execute(select(Equipo).where(Equipo.id.in_(eids)))
        nombres = {e.id: e.nombre for e in res2.scalars().all()}
        for p in out:
            p["local_nombre"] = nombres.get(p["local"], "Por definir")
            p["visit_nombre"] = nombres.get(p["visit"], "Por definir")
    return out

async def list_partidos(db: AsyncSession, torneo_id: str = None, categoria_id: str = None, grupo_id: str = None, fase: str = None, bracket_tipo: str = None):
    query = select(Partido)
    if categoria_id:
        query = query.where(Partido.categoria_id == categoria_id)
    elif torneo_id:
        from app.torneos.models import Categoria, Rama
        query = query.join(Categoria, Partido.categoria_id == Categoria.id).join(Rama, Categoria.rama_id == Rama.id).where(Rama.torneo_id == torneo_id)
    if grupo_id:
        query = query.where(Partido.grupo_id == grupo_id)
    if fase:
        query = query.where(Partido.fase == fase)
    if bracket_tipo:
        query = query.where(Partido.bracket_tipo == bracket_tipo)
    query = query.order_by(Partido.fecha_hora)
    res = await db.execute(query)
    return res.scalars().all()


async def list_partidos_detalle(db: AsyncSession, torneo_id: str = None, categoria_id: str = None, grupo_id: str = None, fase: str = None, bracket_tipo: str = None):
    from collections import defaultdict
    partidos = await list_partidos(db, torneo_id, categoria_id, grupo_id, fase, bracket_tipo)
    if not partidos:
        return []
    ids = [p.id for p in partidos]
    res = await db.execute(select(SetPartido).where(SetPartido.partido_id.in_(ids)).order_by(SetPartido.partido_id, SetPartido.numero_set))
    sets_por_partido = defaultdict(list)
    for s in res.scalars().all():
        sets_por_partido[s.partido_id].append({"numero_set": s.numero_set, "pts_local": s.pts_local, "pts_visitante": s.pts_visitante, "ganador_id": s.ganador_id})
    return [{"id": p.id, "categoria_id": p.categoria_id, "grupo_id": p.grupo_id, "fase": p.fase, "llave": p.llave or 0, "local": p.equipo_local_id, "visit": p.equipo_visit_id, "cancha": p.cancha, "fecha_hora": p.fecha_hora.isoformat() if p.fecha_hora else None, "estado": p.estado, "ganador_id": p.ganador_id, "bracket_tipo": p.bracket_tipo, "arbitro_id": p.arbitro_id, "orden_en_round": p.orden_en_round, "partido_siguiente_id": p.partido_siguiente_id, "sets": sets_por_partido.get(p.id, [])} for p in partidos]

async def get_partido(db: AsyncSession, partido_id: str) -> tuple[Partido, list[SetPartido]]:
    res = await db.execute(select(Partido).where(Partido.id == partido_id))
    partido = res.scalar_one_or_none()
    if not partido:
        raise NotFound("PARTIDO_NOT_FOUND", "Partido no existe", {"id": partido_id})
    res2 = await db.execute(select(SetPartido).where(SetPartido.partido_id == partido_id).order_by(SetPartido.numero_set))
    sets = res2.scalars().all()
    return partido, sets

async def crear_partido_manual(db: AsyncSession, data: dict) -> Partido:
    cat_id = data.get("categoria_id")
    res = await db.execute(select(Categoria).where(Categoria.id == cat_id))
    cat = res.scalar_one_or_none()
    if not cat:
        raise NotFound("CATEGORIA_NOT_FOUND", "Categoria no existe", {"id": cat_id})
    # validate equipos belong to same categoria
    for eid in [data.get("equipo_local_id"), data.get("equipo_visit_id")]:
        if not eid:
            raise BadRequest("EQUIPO_REQUERIDO", "Se requieren dos equipos")
        r = await db.execute(select(Equipo).where(Equipo.id == eid, Equipo.categoria_id == cat_id))
        if not r.scalar_one_or_none():
            raise BadRequest("EQUIPO_INVALIDO", f"Equipo {eid} no pertenece a la categoria")
    if data.get("grupo_id"):
        rg = await db.execute(select(Grupo).where(Grupo.id == data["grupo_id"], Grupo.categoria_id == cat_id))
        if not rg.scalar_one_or_none():
            raise BadRequest("GRUPO_INVALIDO", "El grupo no pertenece a la categoria")
    if data.get("equipo_local_id") == data.get("equipo_visit_id"):
        raise BadRequest("EQUIPOS_IGUALES", "Local y visita no pueden ser el mismo")
    p = Partido(
        categoria_id=cat_id,
        grupo_id=data.get("grupo_id"),
        fase=data.get("fase") or "grupos",
        llave=data.get("llave") or 0,
        equipo_local_id=data["equipo_local_id"],
        equipo_visit_id=data["equipo_visit_id"],
        cancha=data.get("cancha"),
        fecha_hora=data.get("fecha_hora"),
        bracket_tipo=data.get("bracket_tipo") or "general",
        estado="pendiente",
    )
    db.add(p)
    await db.flush()
    if data.get("cancha") or data.get("fecha_hora"):
        await _emitir_cambio_partido(db, p)
    return p

async def _asignar_arbitro(db: AsyncSession, partido: Partido, arbitro_id: str) -> None:
    """Asigna juez al partido (debe estar vinculado al torneo) + notifica."""
    from app.auth.models import User
    from app.auth.service import get_roles_for_user
    from app.torneos.models import Categoria, Rama, TorneoJuez
    res = await db.execute(select(User).where(User.id == arbitro_id))
    if not res.scalar_one_or_none():
        raise NotFound("USER_NOT_FOUND", "Juez no existe", {"id": arbitro_id})
    roles = await get_roles_for_user(db, arbitro_id)
    if "juez_anotador" not in roles and "organizador" not in roles and "super_admin" not in roles:
        raise AppError(400, "NO_ES_JUEZ", "El usuario no tiene rol de juez")
    res2 = await db.execute(select(Rama.torneo_id).join(Categoria, Categoria.rama_id == Rama.id).where(Categoria.id == partido.categoria_id))
    torneo_id = res2.scalar_one_or_none()
    if torneo_id and "juez_anotador" in roles and "organizador" not in roles and "super_admin" not in roles:
        res3 = await db.execute(select(TorneoJuez).where(TorneoJuez.torneo_id == str(torneo_id), TorneoJuez.user_id == str(arbitro_id)))
        if not res3.scalar_one_or_none():
            raise AppError(409, "JUEZ_NO_VINCULADO", "Vincula al juez al torneo antes de asignarlo")
    anterior = partido.arbitro_id
    partido.arbitro_id = arbitro_id
    await db.flush()
    if str(anterior or "") != str(arbitro_id):
        # Conserva el aviso histórico al juez; ahora con contexto y best-effort.
        try:
            from app.notificaciones.service import contexto_partido, notificar_juez
            await notificar_juez(
                await contexto_partido(db, partido), str(arbitro_id),
                FASE_LABEL_NICE.get(partido.fase, partido.fase),
            )
        except Exception:
            import logging
            logging.getLogger("servetrack.notificaciones").warning("aviso a juez no emitido partido=%s", partido.id, exc_info=True)

FASE_LABEL_NICE = {"grupos": "Fase de grupos", "cuartos": "Cuartos", "semi": "Semifinal", "final": "Final", "tercer_puesto": "Tercer puesto"}

async def actualizar_partido(db: AsyncSession, partido_id: str, data: dict, is_organizador: bool = False) -> Partido:
    res = await db.execute(select(Partido).where(Partido.id == partido_id))
    partido = res.scalar_one_or_none()
    if not partido:
        raise NotFound("PARTIDO_NOT_FOUND", "Partido no existe", {"id": partido_id})
    if partido.estado == "finalizado" and not is_organizador:
        raise AppError(400, "PARTIDO_FINALIZADO", "No se puede editar un partido finalizado - solo organizador")
    if getattr(partido, "resultado_tipo", None) == "cancelado":
        raise AppError(400, "PARTIDO_CANCELADO", "No se puede editar un partido cancelado")
    antes = {k: getattr(partido, k) for k in (
        "equipo_local_id", "equipo_visit_id", "cancha", "fecha_hora", "arbitro_id",
        "estado", "resultado_tipo",
    )}
    for k in ["grupo_id", "fase", "llave", "equipo_local_id", "equipo_visit_id", "cancha", "fecha_hora", "bracket_tipo", "arbitro_id"]:
        if k in data and data[k] is not None:
            if k == "arbitro_id":
                await _asignar_arbitro(db, partido, data[k])
            else:
                setattr(partido, k, data[k])
    # validate equipos if changed
    if data.get("equipo_local_id") or data.get("equipo_visit_id"):
        cat_id = partido.categoria_id
        for eid in [partido.equipo_local_id, partido.equipo_visit_id]:
            r = await db.execute(select(Equipo).where(Equipo.id == eid, Equipo.categoria_id == cat_id))
            if not r.scalar_one_or_none():
                raise BadRequest("EQUIPO_INVALIDO", "Equipo no pertenece a la categoria")
    await db.flush()
    await _emitir_cambio_partido(db, partido, antes)
    return partido

async def eliminar_partido(db: AsyncSession, partido_id: str, is_organizador: bool = False):
    res = await db.execute(select(Partido).where(Partido.id == partido_id))
    partido = res.scalar_one_or_none()
    if not partido:
        raise NotFound("PARTIDO_NOT_FOUND", "Partido no existe", {"id": partido_id})
    if partido.estado == "finalizado" and not is_organizador:
        raise AppError(400, "PARTIDO_FINALIZADO", "No se puede eliminar un partido finalizado - solo organizador")
    await db.delete(partido)
    await db.flush()


async def registrar_walkover(db: AsyncSession, partido_id: str, equipo_no_presentado_id: str,
                             confirmado: bool = False, observaciones: str = None) -> Partido:
    """W confirmado: define ganador sin sets. Nunca reprograma otras canchas."""
    if not confirmado:
        raise AppError(400, "W_REQUIERE_CONFIRMACION", "Confirma el registro del W")
    res = await db.execute(select(Partido).where(Partido.id == partido_id))
    partido = res.scalar_one_or_none()
    if not partido:
        raise NotFound("PARTIDO_NOT_FOUND", "Partido no existe", {"id": partido_id})
    actual = getattr(partido, "resultado_tipo", None)
    if partido.estado == "finalizado" or actual:
        raise AppError(400, "PARTIDO_YA_DEFINIDO", "El partido ya tiene resultado")
    local, visit = str(partido.equipo_local_id or ""), str(partido.equipo_visit_id or "")
    ausente = str(equipo_no_presentado_id)
    if ausente not in (local, visit) or not local or not visit:
        raise BadRequest("EQUIPO_W_INVALIDO", "La dupla no presentada debe participar en el partido")
    beneficiado = visit if ausente == local else local
    partido.resultado_tipo = "W"
    partido.walkover_equipo_id = ausente
    partido.ganador_id = beneficiado
    partido.estado = "finalizado"
    partido.finalizado_en = datetime.now(timezone.utc)
    if observaciones:
        partido.observaciones = ((partido.observaciones or "") + f"\nW: {observaciones}").strip()
    await db.flush()
    from app.notificaciones.service import contexto_partido
    ctx = await contexto_partido(db, partido)
    detalle = {
        "dupla_no_presentada": ctx["visit"] if ausente == visit else ctx["local"],
        "dupla_beneficiada": ctx["visit"] if beneficiado == visit else ctx["local"],
        "resultado": "W",
    }
    await _emitir_cambio_partido(db, partido, forzar_evento="match.walkover.confirmed", detalle=detalle)
    return partido


async def cancelar_partido(db: AsyncSession, partido_id: str, motivo: str = None) -> Partido:
    """Cancela sin borrar el registro. Mantiene estado finalizado para no romper CHECK heredado."""
    res = await db.execute(select(Partido).where(Partido.id == partido_id))
    partido = res.scalar_one_or_none()
    if not partido:
        raise NotFound("PARTIDO_NOT_FOUND", "Partido no existe", {"id": partido_id})
    if partido.estado == "finalizado" or getattr(partido, "resultado_tipo", None):
        raise AppError(400, "PARTIDO_YA_DEFINIDO", "El partido ya tiene resultado")
    partido.resultado_tipo = "cancelado"
    partido.estado = "finalizado"
    partido.finalizado_en = datetime.now(timezone.utc)
    partido.observaciones = ((partido.observaciones or "") + f"\nCancelado: {motivo or 'sin motivo'}").strip()
    await db.flush()
    await _emitir_cambio_partido(db, partido, forzar_evento="match.cancelled", detalle={"motivo": motivo})
    return partido


# ============================================================
# Marcador en vivo (bitácora de eventos del juez)
# ============================================================
INDIVIDUAL_TIPOS = {"saque_directo", "defensa", "ataque", "bloqueo", "error_saque", "error_ataque"}
TIEMPOS_LIMITE = {"tiempo_muerto": 2, "tiempo_receso": 2, "tiempo_medico": None}
TIEMPOS_DURACION_SEG = {"tiempo_muerto": 30, "tiempo_receso": 180, "tiempo_medico": 300}

def reglas_partido(cat) -> dict:
    """Reglas efectivas: columnas legacy mandan si el JSON no define; defaults = clásico FIVB."""
    import json as _json
    raw = getattr(cat, "reglas_partido", None) or {}
    if isinstance(raw, str):
        try:
            raw = _json.loads(raw)
        except Exception:
            raw = {}
    g = dict(raw.get("general", {}) or {})
    t = dict(raw.get("tiempos", {}) or {})
    c = dict(raw.get("cambios", {}) or {})
    n_sets = g.get("sets_x_partido") or getattr(cat, "sets_x_partido", 3) or 3
    pts = g.get("puntos_set") or getattr(cat, "puntos_x_set", 21) or 21
    dif2 = getattr(cat, "diferencia_dos_puntos", True)
    if g.get("dif2") is not None:
        dif2 = bool(g.get("dif2"))
    tb_on = g.get("tiebreak_on", True)
    tb_pts = g.get("tiebreak_pts") or 15
    return {
        "sets_x_partido": n_sets,
        "puntos_set": pts,
        "tiebreak_on": bool(tb_on),
        "tiebreak_pts": tb_pts,
        "dif2": bool(dif2),
        "finalizacion": g.get("finalizacion") or "al_ganar",
        "tiempos_enabled": t.get("enabled", True),
        "tiempos_por_set": t.get("por_set", 2),
        "tiempo_duracion_seg": t.get("duracion_seg", 30),
        "intervalos_on": bool(t.get("intervalos_on", False)),
        "intervalo_min": t.get("intervalo_min", 1),
        "cambios_enabled": bool(c.get("enabled", False)),
        "frec_normal": c.get("frec_normal", 7),
        "frec_tiebreak": c.get("frec_tiebreak", 5),
    }
SANCION_TIPOS = {"advertencia", "penalizacion", "descalificacion"}
# accion individual -> (columna principal, columna de intentos o None)
STAT_COLS = {
    "saque_directo": ("saques_directos", "saques_total"),
    "ataque": ("ataques_pts", "ataques_total"),
    "bloqueo": ("bloqueos_pts", None),
    "defensa": ("defensas_dig", None),
    "error_saque": ("errores_propios", "saques_total"),
    "error_ataque": ("errores_propios", "ataques_total"),
}

async def _validar_atleta_lado(db: AsyncSession, partido: Partido, lado: str, atleta_id: str) -> None:
    """Atleta opcional en tarjetas/sanciones: si viene, debe pertenecer al equipo de ese lado."""
    eq_id = partido.equipo_local_id if lado == "local" else partido.equipo_visit_id
    res = await db.execute(select(Atleta).where(Atleta.id == atleta_id))
    atl = res.scalar_one_or_none()
    if not atl:
        raise AppError(400, "ATLETA_INVALIDO", "Atleta no existe")
    if atl.equipo_id != eq_id:
        raise AppError(400, "ATLETA_NO_EN_LADO", "El atleta no pertenece a ese lado")

async def descalificados_set_actual(db: AsyncSession, partido_id: str) -> set:
    """Atletas descalificados vigentes en el set actual (evento activo posterior al último set)."""
    evs = await _live_eventos(db, partido_id)
    ult = 0
    for e in evs:
        if not e.revocado and e.tipo == "set_ganado":
            ult = e.seq
    return {e.atleta_id for e in evs if not e.revocado and e.tipo == "descalificacion" and e.seq > ult and e.atleta_id}

async def verify_juez_partido(db: AsyncSession, partido_id: str, user_id: str, roles: list) -> str:
    """Jueces vinculados y organizadores dueños operan partidos. Devuelve torneo_id."""
    from app.shared.errors import Forbidden, AppError
    if "super_admin" in roles:
        return ""
    if not any(r in roles for r in ("juez_anotador", "organizador")):
        raise Forbidden("Requiere rol de juez, organizador o super admin")
    from app.torneos.models import Categoria, Rama, Torneo, TorneoJuez
    res = await db.execute(select(Partido).where(Partido.id == partido_id))
    partido = res.scalar_one_or_none()
    if not partido:
        raise NotFound("PARTIDO_NOT_FOUND", "Partido no existe", {"id": partido_id})
    res2 = await db.execute(
        select(Rama.torneo_id).join(Categoria, Categoria.rama_id == Rama.id).where(Categoria.id == partido.categoria_id)
    )
    torneo_id = res2.scalar_one_or_none()
    if not torneo_id:
        raise NotFound("TORNEO_NOT_FOUND", "Torneo no encontrado")
    if "organizador" in roles:
        res4 = await db.execute(select(Torneo).where(Torneo.id == torneo_id))
        torneo = res4.scalar_one_or_none()
        if not torneo or str(torneo.organizador_id) != str(user_id):
            raise Forbidden("No eres organizador de este torneo")
        return str(torneo_id)
    try:
        res3 = await db.execute(select(TorneoJuez).where(TorneoJuez.torneo_id == str(torneo_id), TorneoJuez.user_id == str(user_id)))
        vinculado = res3.scalar_one_or_none()
    except Exception as exc:
        raise AppError(409, "MIGRACION_PENDIENTE", "Aplica la migración 015 para gestionar jueces", {"detalle": str(exc)}) from exc
    if not vinculado:
        raise Forbidden("No estás vinculado como juez de este torneo")
    return str(torneo_id)

async def resync_atleta_partido(db: AsyncSession, partido_id: str, atleta_id: str) -> None:
    """Recalcula EstadisticaAtleta desde eventos individuales activos (idempotente: undo incluido)."""
    from app.estadisticas.models import EstadisticaAtleta
    res = await db.execute(select(PartidoEvento).where(PartidoEvento.partido_id == partido_id, PartidoEvento.tipo == "individual", PartidoEvento.atleta_id == atleta_id, PartidoEvento.revocado == False))
    conteo: dict = {}
    for e in res.scalars().all():
        acc = (e.extra or {}).get("tipo", "")
        if acc in STAT_COLS:
            conteo[acc] = conteo.get(acc, 0) + 1
    res2 = await db.execute(select(EstadisticaAtleta).where(EstadisticaAtleta.atleta_id == atleta_id, EstadisticaAtleta.partido_id == partido_id))
    row = res2.scalar_one_or_none()
    if not row:
        row = EstadisticaAtleta(partido_id=partido_id, atleta_id=atleta_id)
        db.add(row)
        await db.flush()
    for acc, (col, intentos) in STAT_COLS.items():
        setattr(row, col, conteo.get(acc, 0))
    tot_ataques = conteo.get("ataque", 0) + conteo.get("error_ataque", 0)
    tot_saques = conteo.get("saque_directo", 0) + conteo.get("error_saque", 0)
    row.ataques_total = tot_ataques
    row.saques_total = tot_saques
    await db.flush()

async def _live_partido(db: AsyncSession, partido_id: str) -> Partido:
    res = await db.execute(select(Partido).where(Partido.id == partido_id))
    partido = res.scalar_one_or_none()
    if not partido:
        raise NotFound("PARTIDO_NOT_FOUND", "Partido no existe", {"id": partido_id})
    return partido

async def _live_eventos(db: AsyncSession, partido_id: str) -> list[PartidoEvento]:
    res = await db.execute(
        select(PartidoEvento).where(PartidoEvento.partido_id == partido_id).order_by(PartidoEvento.seq)
    )
    return list(res.scalars())

def _set_target(cat: Categoria, set_num: int) -> int:
    rg = reglas_partido(cat)
    if rg["sets_x_partido"] in (3, 5) and set_num == rg["sets_x_partido"]:
        return rg["tiebreak_pts"] if rg["tiebreak_on"] else rg["puntos_set"]
    return rg["puntos_set"]

def _punto_numero_en_set(eventos: list[PartidoEvento], set_ganado_seq: int) -> int:
    return sum(1 for e in eventos if not e.revocado and e.tipo == "punto" and e.seq > set_ganado_seq) + 1

async def live_snapshot_public(db: AsyncSession, partido_id: str) -> dict:
    """Snapshot público solo de torneos publicados."""
    from app.torneos.service import get_torneo_publico
    partido = await _live_partido(db, partido_id)
    res = await db.execute(
        select(Rama.torneo_id).join(Categoria, Categoria.rama_id == Rama.id).where(Categoria.id == partido.categoria_id)
    )
    torneo_id = res.scalar_one_or_none()
    await get_torneo_publico(db, str(torneo_id))
    return await live_snapshot(db, partido_id)


async def live_snapshot(db: AsyncSession, partido_id: str) -> dict:
    """Estado completo y derivado del marcador en vivo."""
    partido = await _live_partido(db, partido_id)
    res = await db.execute(select(SetPartido).where(SetPartido.partido_id == partido_id).order_by(SetPartido.numero_set))
    sets = list(res.scalars())
    res = await db.execute(select(Categoria).where(Categoria.id == partido.categoria_id))
    cat = res.scalar_one_or_none()
    if not cat:
        raise NotFound("CATEGORIA_NOT_FOUND", "Categoría no encontrada")
    res_t = await db.execute(select(Rama.torneo_id).where(Rama.id == cat.rama_id))
    torneo_id = res_t.scalar_one_or_none()
    _rg = reglas_partido(cat)

    equipo_ids = [eid for eid in (partido.equipo_local_id, partido.equipo_visit_id) if eid]
    equipos: dict = {}
    atletas: dict = {}
    orden: dict = {"local": [], "visitante": []}
    if equipo_ids:
        res = await db.execute(select(Equipo).where(Equipo.id.in_(equipo_ids)))
        for eq in res.scalars():
            equipos[eq.id] = {"id": eq.id, "nombre": eq.nombre}
        res = await db.execute(select(Atleta).where(Atleta.equipo_id.in_(equipo_ids)))
        for at in res.scalars():
            atletas[at.id] = {"id": at.id, "nombre_completo": at.nombre_completo, "equipo_id": at.equipo_id}
            lado = "local" if at.equipo_id == partido.equipo_local_id else "visitante"
            orden[lado].append(at.id)

    eventos = await _live_eventos(db, partido_id)
    activos = [e for e in eventos if not e.revocado]

    # Set actual = último set archivado + 1
    current_set = (sets[-1].numero_set + 1) if sets else 1

    # Puntos en juego: eventos 'punto' posteriores al último 'set_ganado' activo
    ultimo_set_iter = 0
    for e in activos:
        if e.tipo == "set_ganado":
            ultimo_set_iter = e.seq
    score = {"local": 0, "visitante": 0}
    ultimo_punto = None
    for e in activos:
        if e.tipo == "punto" and e.seq > ultimo_set_iter:
            score[e.lado] = score.get(e.lado, 0) + 1
            ultimo_punto = e

    sets_ganados = {"local": 0, "visitante": 0}
    for s in sets:
        if s.ganador_id == partido.equipo_local_id:
            sets_ganados["local"] += 1
        elif s.ganador_id == partido.equipo_visit_id:
            sets_ganados["visitante"] += 1

    def _lado_de(atleta_id: str) -> str:
        if not atleta_id or atleta_id not in atletas:
            return ""
        eq = atletas[atleta_id]["equipo_id"]
        return "local" if eq == partido.equipo_local_id else ("visitante" if eq == partido.equipo_visit_id else "")

    # Orden de saque por dupla (último orden_saque activo por lado, si existe)
    vistos = set()
    for e in reversed(activos):
        if e.tipo == "orden_saque" and e.lado in orden and e.lado not in vistos:
            lista = (e.extra or {}).get("orden") or []
            if len(lista) == 2:
                orden[e.lado] = lista
                vistos.add(e.lado)

    # Rotación de saque (sideout real): si saca y gana repite sacador; si recibe
    # y gana (sideout), saca el siguiente de su orden. Un evento saque manual
    # reancla el puntero. idx[lado] = índice en orden[lado] del PRÓXIMO sacador.
    desc_vig = {e.atleta_id for e in activos if e.tipo == "descalificacion" and e.seq > ultimo_set_iter and e.atleta_id}

    def _idx_en(od, aid):
        try:
            return od.index(aid)
        except ValueError:
            return 0

    def _saltar_desc(od, i):
        for _ in range(len(od)):
            if od[i % len(od)] not in desc_vig:
                return i % len(od)
            i += 1
        return None

    idx = {"local": 0, "visitante": 0}
    srv = {"local": None, "visitante": None}
    sirviendo = None
    for e in activos:
        if e.tipo in ("saque", "saque_inicial") and e.atleta_id:
            ld = _lado_de(e.atleta_id) or (e.lado if e.lado in orden else None)
            od = orden.get(ld) or [] if ld else []
            if ld and od and e.atleta_id not in desc_vig:
                sirviendo = ld
                srv[ld] = e.atleta_id
                j = _saltar_desc(od, _idx_en(od, e.atleta_id) + 1)
                idx[ld] = j if j is not None else 0
        elif e.tipo == "punto" and e.lado in ("local", "visitante"):
            if sirviendo is None:
                sirviendo = e.lado
                od = orden.get(sirviendo) or []
                if od:
                    j = _saltar_desc(od, idx[sirviendo])
                    if j is not None:
                        srv[sirviendo] = od[j]
                        idx[sirviendo] = (j + 1) % len(od)
            elif e.lado != sirviendo:
                sirviendo = e.lado
                od = orden.get(sirviendo) or []
                if od:
                    j = _saltar_desc(od, idx[sirviendo])
                    if j is not None:
                        srv[sirviendo] = od[j]
                        idx[sirviendo] = (j + 1) % len(od)

    def _siguiente(ld):
        od = orden.get(ld) or []
        if not od:
            return None
        j = _saltar_desc(od, idx[ld])
        return od[j] if j is not None else None

    saque = {"lado": sirviendo, "atleta_id": srv.get(sirviendo) if sirviendo else None}
    if sirviendo and saque["atleta_id"] in desc_vig:
        saque["atleta_id"] = _siguiente(sirviendo)
    rotacion = {}
    for ld in ("local", "visitante"):
        od = orden.get(ld) or []
        rotacion[ld] = {"orden": od, "idx": idx[ld] % len(od) if od else 0,
                        "siguiente_atleta_id": _siguiente(ld)}
    # próximo saque: si el set está vacío, alterna respecto al primer saque del set anterior
    proximo = {"lado": sirviendo, "atleta_id": saque["atleta_id"]}
    hay_puntos = any(e.tipo == "punto" and e.seq > ultimo_set_iter for e in activos)
    if not hay_puntos:
        ant = [e for e in activos if e.seq <= ultimo_set_iter]
        ult_ant = 0
        for e in ant:
            if e.tipo == "set_ganado":
                ult_ant = e.seq
        primero_previo = None
        for e in ant:
            if e.seq <= ult_ant:
                continue
            if e.tipo in ("saque", "saque_inicial") and e.atleta_id:
                primero_previo = _lado_de(e.atleta_id) or None
                break
            if e.tipo == "punto" and e.lado in ("local", "visitante") and primero_previo is None:
                primero_previo = e.lado
        lado_prox = ("visitante" if primero_previo == "local" else "local") if primero_previo else None
        if lado_prox and orden.get(lado_prox):
            proximo = {"lado": lado_prox, "atleta_id": _siguiente(lado_prox)}
            if sirviendo is None:
                saque = dict(proximo)

    # Tiempos y tarjetas
    tiempos = {"local": {"tiempo_muerto": 0, "tiempo_receso": 0, "tiempo_medico": 0},
               "visitante": {"tiempo_muerto": 0, "tiempo_receso": 0, "tiempo_medico": 0}}
    tarjetas = {"local": {"amarillas": 0, "rojas": 0}, "visitante": {"amarillas": 0, "rojas": 0}}
    for e in activos:
        if not e.lado or e.lado not in tiempos:
            continue
        if e.tipo in tiempos[e.lado]:
            if e.seq > ultimo_set_iter:
                tiempos[e.lado][e.tipo] += 1
        elif e.tipo == "tarjeta_amarilla":
            tarjetas[e.lado]["amarillas"] += 1
        elif e.tipo == "tarjeta_roja":
            tarjetas[e.lado]["rojas"] += 1

    # Acciones individuales por atleta
    individuales: dict = {}
    for e in activos:
        if e.tipo != "individual" or not e.atleta_id:
            continue
        ind = individuales.setdefault(e.atleta_id, {"saque_directo": 0, "defensa": 0, "ataque": 0, "bloqueo": 0, "error_saque": 0, "error_ataque": 0})
        accion = (e.extra or {}).get("tipo", "ataque")
        if accion in ind:
            ind[accion] += 1

    # Sanciones no-tarjeta (advertencia/penalizacion/descalificacion) por lado
    sanciones_detalle: dict = {"local": {}, "visitante": {}}
    for e in activos:
        if e.tipo != "sancion" or not e.lado or e.lado not in sanciones_detalle:
            continue
        acc = (e.extra or {}).get("tipo", "advertencia")
        sanciones_detalle[e.lado][acc] = sanciones_detalle[e.lado].get(acc, 0) + 1
    # Sanciones por atleta (tarjetas + sanciones con atleta_id)
    sanciones_jugador: dict = {}
    for e in activos:
        if e.tipo not in ("tarjeta_amarilla", "tarjeta_roja", "sancion", "descalificacion") or not e.atleta_id:
            continue
        lab = e.tipo
        if e.tipo == "sancion":
            lab = str((e.extra or {}).get("tipo", "sancion"))
        ind = sanciones_jugador.setdefault(e.atleta_id, {"amarillas": 0, "rojas": 0, "otras": 0, "descalificado": False})
        if e.tipo == "tarjeta_amarilla":
            ind["amarillas"] += 1
        elif e.tipo == "tarjeta_roja":
            ind["rojas"] += 1
        elif e.tipo == "descalificacion":
            ind["descalificado"] = True
        else:
            ind["otras"] += 1

    # Lados invertidos (cambio de lado impar)
    n_cambios = sum(1 for e in activos if e.tipo == "cambio_lado")

    # ¿Se puede cerrar el set? (tope con/sin alargues, según reglas)
    target = _set_target(cat, current_set)
    require2 = _rg["dif2"]
    l, v = score["local"], score["visitante"]
    w = max(l, v)
    lo = min(l, v)
    can_cerrar = (w >= target and w - lo >= 2) if require2 else (w == target)

    historial = [
        {"id": e.id, "seq": e.seq, "tipo": e.tipo, "lado": e.lado, "atleta_id": e.atleta_id,
         "razon": e.razon, "numero": e.numero, "extra": e.extra,
         "creado_at": e.creado_at.isoformat() if e.creado_at else None}
        for e in activos
    ][-40:]

    return {
        "partido": {
            "id": partido.id,
            "estado": partido.estado,
            "torneo_id": torneo_id,
            "fase": partido.fase,
            "llave": partido.llave,
            "cancha": partido.cancha,
            "fecha_hora": partido.fecha_hora.isoformat() if partido.fecha_hora else None,
            "equipo_local_id": partido.equipo_local_id,
            "equipo_visit_id": partido.equipo_visit_id,
            "ganador_id": partido.ganador_id,
            "categoria": {
                "sets_x_partido": _rg["sets_x_partido"],
                "puntos_x_set": _rg["puntos_set"],
                "diferencia_dos_puntos": _rg["dif2"],
            },
        },
        "equipos": equipos,
        "atletas": atletas,
        "sets": [{"numero_set": s.numero_set, "pts_local": s.pts_local, "pts_visitante": s.pts_visitante, "ganador_id": s.ganador_id} for s in sets],
        "current_set": current_set,
        "set_target": target,
        "score": score,
        "sets_ganados": sets_ganados,
        "saque": saque,
        "orden": orden,
        "rotacion": rotacion,
        "proximo_saque": proximo,
        "tiempos": tiempos,
        "tiempos_duracion_seg": {**TIEMPOS_DURACION_SEG, "tiempo_muerto": _rg["tiempo_duracion_seg"]},
        "reglas": _rg,
        "observaciones": getattr(partido, "observaciones", None),
        "tarjetas": tarjetas,
        "sanciones_detalle": sanciones_detalle,
        "sanciones_jugador": sanciones_jugador,
        "sorteo": {"ganador_id": getattr(partido, "sorteo_ganador_id", None)},
        "saque_info": {"equipo_id": getattr(partido, "saque_equipo_id", None), "atleta_id": getattr(partido, "saque_atleta_id", None)},
        "iniciado_en": partido.iniciado_en.isoformat() if getattr(partido, "iniciado_en", None) else None,
        "finalizado_en": partido.finalizado_en.isoformat() if getattr(partido, "finalizado_en", None) else None,
        "individuales": individuales,
        "lados_invertidos": n_cambios % 2 == 1,
        "can_cerrar_set": can_cerrar,
        "historial": historial,
    }

async def live_evento(db: AsyncSession, partido_id: str, data) -> dict:
    """Registra una acción del juez y devuelve el snapshot actualizado."""
    partido = await _live_partido(db, partido_id)
    tipo = getattr(data, "tipo", data.get("tipo") if isinstance(data, dict) else None)
    lado = getattr(data, "lado", None) if not isinstance(data, dict) else data.get("lado")
    atleta_id = getattr(data, "atleta_id", None) if not isinstance(data, dict) else data.get("atleta_id")
    razon = getattr(data, "razon", None) if not isinstance(data, dict) else data.get("razon")
    numero = getattr(data, "numero", None) if not isinstance(data, dict) else data.get("numero")
    extra = getattr(data, "extra", None) if not isinstance(data, dict) else data.get("extra")

    if partido.estado == "finalizado" and tipo != "cambio_lado":
        raise AppError(400, "PARTIDO_FINALIZADO", "Partido finalizado - no se pueden registrar acciones")

    eventos = await _live_eventos(db, partido_id)
    seq = (eventos[-1].seq + 1) if eventos else 1

    if tipo == "inicio":
        if partido.estado == "pendiente":
            partido.estado = "en_juego"
    elif tipo == "punto":
        if lado not in ("local", "visitante"):
            raise AppError(400, "LADO_REQUERIDO", "Punto requiere lado local/visitante")
        if not partido.equipo_local_id or not partido.equipo_visit_id:
            raise AppError(400, "EQUIPOS_FALTANTES", "El partido no tiene los dos equipos")
        ultimo_set_iter = 0
        for e in eventos:
            if not e.revocado and e.tipo == "set_ganado":
                ultimo_set_iter = e.seq
        numero = _punto_numero_en_set(eventos, ultimo_set_iter)
    elif tipo == "set_ganado":
        if lado not in ("local", "visitante"):
            raise AppError(400, "LADO_REQUERIDO", "Set ganado requiere lado local/visitante")
        snap = await live_snapshot(db, partido_id)
        if not snap["can_cerrar_set"]:
            target = snap["set_target"]
            raise AppError(400, "SET_INCOMPLETO", f"El set {snap['current_set']} aún no se completa (tope {target} con ventaja de 2)")
        numero = snap["current_set"]
    elif tipo in TIEMPOS_LIMITE:
        if lado not in ("local", "visitante"):
            raise AppError(400, "LADO_REQUERIDO", f"{tipo} requiere lado local/visitante")
        res_cat = await db.execute(select(Categoria).where(Categoria.id == partido.categoria_id))
        rg = reglas_partido(res_cat.scalar_one_or_none() or partido)
        if tipo == "tiempo_muerto" and not rg["tiempos_enabled"]:
            raise AppError(409, "TIEMPOS_DESACTIVADOS", "Los tiempos muertos están desactivados en este torneo")
        limite = rg["tiempos_por_set"] if tipo == "tiempo_muerto" else TIEMPOS_LIMITE[tipo]
        if limite is not None:
            snap = await live_snapshot(db, partido_id)
            usados = snap["tiempos"][lado][tipo]
            if usados >= limite:
                raise AppError(400, "LIMITE_TIEMPOS", f"{tipo}: máximo {limite} por set ({lado})")
    elif tipo in ("tarjeta_amarilla", "tarjeta_roja"):
        if lado not in ("local", "visitante"):
            raise AppError(400, "LADO_REQUERIDO", "Tarjeta requiere lado local/visitante")
        if razon and razon not in ("demora", "conducta", "antideportiva"):
            raise AppError(400, "RAZON_INVALIDA", "razon debe ser 'demora', 'conducta' o 'antideportiva'")
        if atleta_id:
            await _validar_atleta_lado(db, partido, lado, atleta_id)
    elif tipo == "descalificacion":
        if partido.estado != "en_juego":
            raise AppError(400, "PARTIDO_NO_EN_JUEGO", "Solo se puede descalificar con el partido en juego")
        if lado not in ("local", "visitante"):
            raise AppError(400, "LADO_REQUERIDO", "Descalificación requiere lado local/visitante")
        if not atleta_id:
            raise AppError(400, "ATLETA_REQUERIDO", "Descalificación requiere atleta_id")
        res_atl = await db.execute(select(Atleta).where(Atleta.id == atleta_id))
        atl = res_atl.scalar_one_or_none()
        if not atl:
            raise AppError(400, "ATLETA_INVALIDO", "Atleta no existe")
        eq_lado = partido.equipo_local_id if lado == "local" else partido.equipo_visit_id
        if atl.equipo_id != eq_lado:
            raise AppError(400, "ATLETA_NO_EN_LADO", "El atleta no pertenece a ese lado")
        if atl.id in await descalificados_set_actual(db, partido_id):
            raise AppError(409, "YA_DESCALIFICADO", "El atleta ya está descalificado en este set")
    elif tipo == "saque":
        if not atleta_id:
            raise AppError(400, "ATLETA_REQUERIDO", "Saque requiere atleta_id")
        res = await db.execute(select(Atleta).where(Atleta.id == atleta_id))
        if not res.scalar_one_or_none():
            raise AppError(400, "ATLETA_INVALIDO", "Atleta no existe")
        if atleta_id in await descalificados_set_actual(db, partido_id):
            raise AppError(409, "ATLETA_DESCALIFICADO", "Atleta descalificado en este set")
    elif tipo == "orden_saque":
        if lado not in ("local", "visitante"):
            raise AppError(400, "LADO_REQUERIDO", "orden_saque requiere lado")
        orden_lista = (extra or {}).get("orden") or []
        if len(orden_lista) != 2 or not all(orden_lista):
            raise AppError(400, "ORDEN_INVALIDO", "extra.orden debe tener 2 atleta_ids")
    elif tipo == "cambio_lado":
        pass
    elif tipo == "sorteo":
        eq_id = (extra or {}).get("equipo_id")
        if eq_id not in (partido.equipo_local_id, partido.equipo_visit_id):
            raise AppError(400, "SORTEO_INVALIDO", "extra.equipo_id debe ser un equipo del partido")
        partido.sorteo_ganador_id = eq_id
    elif tipo == "saque_inicial":
        if not atleta_id:
            raise AppError(400, "ATLETA_REQUERIDO", "Saque inicial requiere atleta_id")
        res = await db.execute(select(Atleta).where(Atleta.id == atleta_id))
        atl = res.scalar_one_or_none()
        if not atl:
            raise AppError(400, "ATLETA_INVALIDO", "Atleta no existe")
        if atl.equipo_id not in (partido.equipo_local_id, partido.equipo_visit_id):
            raise AppError(400, "ATLETA_NO_EN_PARTIDO", "Atleta no pertenece a este partido")
        if atl.id in await descalificados_set_actual(db, partido_id):
            raise AppError(409, "ATLETA_DESCALIFICADO", "Atleta descalificado en este set")
        partido.saque_equipo_id = atl.equipo_id
        partido.saque_atleta_id = atl.id
    elif tipo == "sancion":
        acc = (extra or {}).get("tipo", "")
        if acc not in SANCION_TIPOS:
            raise AppError(400, "SANCION_INVALIDA", f"extra.tipo debe ser uno de {sorted(SANCION_TIPOS)}")
        if lado not in ("local", "visitante"):
            raise AppError(400, "LADO_REQUERIDO", "Sanción requiere lado local/visitante")
        if atleta_id:
            await _validar_atleta_lado(db, partido, lado, atleta_id)
    elif tipo == "individual":
        if not atleta_id:
            raise AppError(400, "ATLETA_REQUERIDO", "acción individual requiere atleta_id")
        accion = (extra or {}).get("tipo", "")
        if accion not in INDIVIDUAL_TIPOS:
            raise AppError(400, "ACCION_INVALIDA", f"extra.tipo debe ser uno de {sorted(INDIVIDUAL_TIPOS)}")
        res_atl = await db.execute(select(Atleta).where(Atleta.id == atleta_id))
        atl = res_atl.scalar_one_or_none()
        if not atl:
            raise AppError(400, "ATLETA_INVALIDO", "Atleta no existe")
        if atl.equipo_id not in (partido.equipo_local_id, partido.equipo_visit_id):
            raise AppError(400, "ATLETA_NO_EN_PARTIDO", "Atleta no pertenece a este partido")
        if atl.id in await descalificados_set_actual(db, partido_id):
            raise AppError(409, "ATLETA_DESCALIFICADO", "Atleta descalificado en este set: sus acciones no cuentan")
    else:
        raise AppError(400, "TIPO_INVALIDO", f"Tipo de evento no soportado: {tipo}")

    evento = PartidoEvento(partido_id=partido_id, seq=seq, tipo=tipo, lado=lado, atleta_id=atleta_id, razon=razon, numero=numero, extra=extra)
    db.add(evento)
    await db.flush()
    if tipo == "individual" and atleta_id:
        await resync_atleta_partido(db, partido_id, atleta_id)
    if tipo == "punto" and partido.estado == "en_juego":
        await _auto_cambio_lado(db, partido)

    if tipo == "tarjeta_amarilla" and razon == "demora":
        # 2da demora del set: escalada automática a roja + punto y saque al rival
        evs2 = await _live_eventos(db, partido_id)
        ult2 = 0
        for e in evs2:
            if not e.revocado and e.tipo == "set_ganado":
                ult2 = e.seq
        demoras = [e for e in evs2 if not e.revocado and e.tipo == "tarjeta_amarilla" and e.lado == lado and (e.razon or "") == "demora" and e.seq > ult2]
        if len(demoras) >= 2:
            rival = "visitante" if lado == "local" else "local"
            base = evs2[-1].seq
            # flush 1x1: el batch multi-fila de eventos falla (sentinel UUID)
            db.add(PartidoEvento(partido_id=partido_id, seq=base + 1, tipo="tarjeta_roja", lado=lado, razon="demora", extra={"auto": "demora", "origen_evento": str(evento.id)}))
            await db.flush()
            db.add(PartidoEvento(partido_id=partido_id, seq=base + 2, tipo="punto", lado=rival, extra={"auto": "demora"}))
            await db.flush()

    if tipo == "set_ganado":
        snap = await live_snapshot(db, partido_id)
        ganador_lado = "local" if snap["score"]["local"] > snap["score"]["visitante"] else "visitante"
        await _cerrar_set(db, partido, ganador_lado, ignorar_seq=seq)
    elif tipo == "descalificacion":
        # amarilla+roja: el set termina aquí, puntos restantes al rival
        rival = "visitante" if lado == "local" else "local"
        evs = await _live_eventos(db, partido_id)
        seq2 = evs[-1].seq + 1
        db.add(PartidoEvento(partido_id=partido_id, seq=seq2, tipo="set_ganado", lado=rival,
                             extra={"origen": "descalificacion", "origen_evento": str(evento.id), "descalificado_atleta_id": atleta_id}))
        await db.flush()
        await _cerrar_set(db, partido, rival, ignorar_seq=seq2)

    return await live_snapshot(db, partido_id)

async def _auto_cambio_lado(db: AsyncSession, partido: Partido) -> None:
    """Cambio de campo automático cada N puntos combinados del set (reglas)."""
    from sqlalchemy import func as _func
    res_cat = await db.execute(select(Categoria).where(Categoria.id == partido.categoria_id))
    rg = reglas_partido(res_cat.scalar_one_or_none())
    if not rg["cambios_enabled"]:
        return
    snap = await live_snapshot(db, partido.id)
    total = snap["score"]["local"] + snap["score"]["visitante"]
    if total <= 0:
        return
    es_tie = rg["sets_x_partido"] in (3, 5) and snap["current_set"] == rg["sets_x_partido"] and rg["tiebreak_on"]
    n = rg["frec_tiebreak"] if es_tie else rg["frec_normal"]
    try:
        n = max(1, int(n))
    except Exception:
        return
    evs = await _live_eventos(db, partido.id)
    ult = 0
    for e in evs:
        if not e.revocado and e.tipo == "set_ganado":
            ult = e.seq
    hechos = sum(1 for e in evs if not e.revocado and e.tipo == "cambio_lado" and e.seq > ult)
    if total // n > hechos:
        base = evs[-1].seq if evs else 0
        db.add(PartidoEvento(partido_id=partido.id, seq=base + 1, tipo="cambio_lado", extra={"auto": True, "cada": n}))
        await db.flush()

async def _cerrar_set(db: AsyncSession, partido: Partido, ganador_lado: str, ignorar_seq: int = None) -> None:
    """Registra el SetPartido, avanza ganador/finaliza y cambia de lado automáticamente.
    ignorar_seq: el propio evento set_ganado recién creado no debe resetear el marcador que cierra."""
    partido_id = partido.id
    snap = await live_snapshot(db, partido_id)
    set_num = snap["current_set"]
    ganador = partido.equipo_local_id if ganador_lado == "local" else partido.equipo_visit_id
    score_l, score_v = snap["score"]["local"], snap["score"]["visitante"]
    if ignorar_seq is not None:
        evs = await _live_eventos(db, partido_id)
        ult = 0
        for e in evs:
            if not e.revocado and e.tipo == "set_ganado" and e.seq != ignorar_seq:
                ult = e.seq
        sc = {"local": 0, "visitante": 0}
        for e in evs:
            if not e.revocado and e.tipo == "punto" and e.seq > ult:
                sc[e.lado] = sc.get(e.lado, 0) + 1
        score_l, score_v = sc["local"], sc["visitante"]
    sp = SetPartido(partido_id=partido_id, numero_set=set_num, pts_local=score_l, pts_visitante=score_v, ganador_id=ganador)
    db.add(sp)
    await db.flush()
    res_cat = await db.execute(select(Categoria).where(Categoria.id == partido.categoria_id))
    cat = res_cat.scalar_one_or_none()
    rg = reglas_partido(cat)
    n_sets = rg["sets_x_partido"]
    wins_l = snap["sets_ganados"]["local"] + (1 if ganador == partido.equipo_local_id else 0)
    wins_v = snap["sets_ganados"]["visitante"] + (1 if ganador == partido.equipo_visit_id else 0)
    if rg["finalizacion"] == "todos_los_sets":
        # se juegan todos los sets; el ganador es quien más sets ganó
        if wins_l + wins_v >= n_sets:
            partido.ganador_id = partido.equipo_local_id if wins_l > wins_v else (partido.equipo_visit_id if wins_v > wins_l else None)
            partido.estado = "finalizado"
    elif n_sets == 2:
        if set_num >= 2:
            pts_l = sum(s["pts_local"] for s in snap["sets"]) + score_l
            pts_v = sum(s["pts_visitante"] for s in snap["sets"]) + score_v
            if wins_l == 2 or wins_v == 2:
                partido.ganador_id = partido.equipo_local_id if wins_l == 2 else partido.equipo_visit_id
            elif wins_l == wins_v:
                partido.ganador_id = partido.equipo_local_id if pts_l > pts_v else (partido.equipo_visit_id if pts_v > pts_l else None)
            partido.estado = "finalizado"
    elif n_sets == 1:
        partido.ganador_id = ganador
        partido.estado = "finalizado"
    else:
        sets_needed = (n_sets // 2) + 1
        if wins_l >= sets_needed:
            partido.ganador_id = partido.equipo_local_id
            partido.estado = "finalizado"
        elif wins_v >= sets_needed:
            partido.ganador_id = partido.equipo_visit_id
            partido.estado = "finalizado"
    await db.flush()
    if partido.estado == "finalizado":
        totales_snap = await live_snapshot(db, partido_id)
        partido.tarjetas_amarillas_local = totales_snap["tarjetas"]["local"]["amarillas"]
        partido.tarjetas_rojas_local = totales_snap["tarjetas"]["local"]["rojas"]
        partido.tarjetas_amarillas_visit = totales_snap["tarjetas"]["visitante"]["amarillas"]
        partido.tarjetas_rojas_visit = totales_snap["tarjetas"]["visitante"]["rojas"]
        await db.flush()
        await _avanzar_ganador(db, partido)
    # cambio de lado automático al terminar el set
    evs = await _live_eventos(db, partido_id)
    db.add(PartidoEvento(partido_id=partido_id, seq=(evs[-1].seq + 1 if evs else 1), tipo="cambio_lado", extra={"auto": True}))
    await db.flush()

async def live_undo(db: AsyncSession, partido_id: str) -> dict:
    """Revoca la última acción del juez (deshacer)."""
    partido = await _live_partido(db, partido_id)
    res = await db.execute(
        select(PartidoEvento).where(PartidoEvento.partido_id == partido_id, PartidoEvento.revocado == False).order_by(desc(PartidoEvento.seq))
    )
    ultimo = res.scalars().first()
    if not ultimo:
        raise AppError(400, "NADA_PARA_DESHACER", "No hay acciones para deshacer")
    ultimo.revocado = True
    if ultimo.tipo == "individual" and ultimo.atleta_id:
        await resync_atleta_partido(db, partido_id, ultimo.atleta_id)
    if ultimo.tipo == "descalificacion":
        # revocar en cascada el set cerrado por esta descalificación
        res_link = await db.execute(select(PartidoEvento).where(PartidoEvento.partido_id == partido_id, PartidoEvento.tipo == "set_ganado", PartidoEvento.revocado == False).order_by(desc(PartidoEvento.seq)))
        for cand in res_link.scalars().all():
            if (cand.extra or {}).get("origen_evento") == str(ultimo.id):
                cand.revocado = True
                res_sp = await db.execute(select(SetPartido).where(SetPartido.partido_id == partido_id).order_by(desc(SetPartido.numero_set)).limit(1))
                sp = res_sp.scalars().first()
                if sp:
                    await db.delete(sp)
                if partido.estado == "finalizado":
                    partido.estado = "en_juego"
                    partido.ganador_id = None
                break
        await db.flush()
    if ultimo.tipo == "set_ganado":
        res2 = await db.execute(select(SetPartido).where(SetPartido.partido_id == partido_id).order_by(desc(SetPartido.numero_set)).limit(1))
        sp = res2.scalars().first()
        if sp:
            await db.delete(sp)
        if partido.estado == "finalizado":
            partido.estado = "en_juego"
            partido.ganador_id = None
    elif ultimo.tipo == "inicio":
        if partido.estado == "en_juego":
            partido.estado = "pendiente"
    await db.flush()
    return await live_snapshot(db, partido_id)

async def iniciar_partido(db: AsyncSession, partido_id: str, sorteo_ganador_id: str, saque_equipo_id: str, saque_atleta_id: str, user_id: str, orden_local: list = None, orden_visitante: list = None) -> dict:
    """Sorteo + primer saque e inicio del partido (pendiente -> en_juego)."""
    from datetime import datetime, timezone
    partido = await _live_partido(db, partido_id)
    if partido.estado == "finalizado":
        raise AppError(400, "PARTIDO_FINALIZADO", "Partido finalizado - no se puede iniciar")
    if partido.estado == "en_juego":
        raise AppError(409, "PARTIDO_YA_INICIADO", "El partido ya está en juego")
    if not partido.equipo_local_id or not partido.equipo_visit_id:
        raise AppError(400, "EQUIPOS_FALTANTES", "El partido no tiene los dos equipos")
    if sorteo_ganador_id not in (partido.equipo_local_id, partido.equipo_visit_id):
        raise AppError(400, "SORTEO_INVALIDO", "El ganador del sorteo debe ser un equipo del partido")
    if saque_equipo_id not in (partido.equipo_local_id, partido.equipo_visit_id):
        raise AppError(400, "SAQUE_INVALIDO", "El equipo de saque debe ser un equipo del partido")
    res = await db.execute(select(Atleta).where(Atleta.id == saque_atleta_id))
    atl = res.scalar_one_or_none()
    if not atl:
        raise AppError(400, "ATLETA_INVALIDO", "Atleta no existe")
    if atl.equipo_id != saque_equipo_id:
        raise AppError(400, "ATLETA_NO_EN_EQUIPO", "El sacador debe pertenecer al equipo de saque")
    partido.sorteo_ganador_id = sorteo_ganador_id
    partido.saque_equipo_id = saque_equipo_id
    partido.saque_atleta_id = saque_atleta_id
    partido.arbitro_id = user_id
    partido.estado = "en_juego"
    partido.iniciado_en = datetime.now(timezone.utc)
    partido.iniciado_por = user_id
    await db.flush()
    for lado, ord_list in (("local", orden_local), ("visitante", orden_visitante)):
        if not ord_list:
            continue
        eq_id = partido.equipo_local_id if lado == "local" else partido.equipo_visit_id
        if len(ord_list) != 2 or not all(ord_list):
            raise AppError(400, "ORDEN_INVALIDO", f"Orden de {lado} debe tener 2 atleta_ids")
        res_o = await db.execute(select(Atleta).where(Atleta.id.in_(ord_list)))
        ats_o = {a.id: a for a in res_o.scalars().all()}
        if len(ats_o) != 2 or any(a.equipo_id != eq_id for a in ats_o.values()):
            raise AppError(400, "ORDEN_INVALIDO", f"Orden de {lado} debe ser con atletas de ese lado")
    eventos = await _live_eventos(db, partido_id)
    seq = [(eventos[-1].seq + 1) if eventos else 1]
    # flush 1x1: el batch multi-fila de eventos falla (sentinel UUID)

    async def _ev(**kw):
        db.add(PartidoEvento(partido_id=partido_id, seq=seq[0], **kw))
        await db.flush()
        seq[0] += 1

    await _ev(tipo="sorteo", extra={"equipo_id": sorteo_ganador_id})
    await _ev(tipo="saque_inicial", atleta_id=saque_atleta_id, lado=("local" if saque_equipo_id == partido.equipo_local_id else "visitante"))
    if orden_local:
        await _ev(tipo="orden_saque", lado="local", extra={"orden": orden_local})
    if orden_visitante:
        await _ev(tipo="orden_saque", lado="visitante", extra={"orden": orden_visitante})
    await _ev(tipo="inicio")
    return await live_snapshot(db, partido_id)

async def finalizar_partido(db: AsyncSession, partido_id: str) -> dict:
    """Cierre explícito del partido con resumen. Idempotente si ya finalizó."""
    from datetime import datetime, timezone
    partido = await _live_partido(db, partido_id)
    if partido.estado == "finalizado":
        snap = await live_snapshot(db, partido_id)
        return {"resumen": _resumen_final(partido, snap), "snapshot": snap}
    res = await db.execute(select(SetPartido).where(SetPartido.partido_id == partido_id).order_by(SetPartido.numero_set))
    sets = list(res.scalars())
    res_cat = await db.execute(select(Categoria).where(Categoria.id == partido.categoria_id))
    cat = res_cat.scalar_one_or_none()
    needed = ((cat.sets_x_partido if cat else 3) // 2) + 1
    wl = sum(1 for s in sets if s.ganador_id == partido.equipo_local_id)
    wv = sum(1 for s in sets if s.ganador_id == partido.equipo_visit_id)
    if wl < needed and wv < needed:
        raise AppError(409, "PARTIDO_SIN_DEFINIR", f"Faltan sets para definir ganador (van {wl}-{wv}, se necesitan {needed})")
    partido.ganador_id = partido.equipo_local_id if wl >= needed else partido.equipo_visit_id
    partido.estado = "finalizado"
    partido.finalizado_en = datetime.now(timezone.utc)
    snap = await live_snapshot(db, partido_id)
    partido.tarjetas_amarillas_local = snap["tarjetas"]["local"]["amarillas"]
    partido.tarjetas_rojas_local = snap["tarjetas"]["local"]["rojas"]
    partido.tarjetas_amarillas_visit = snap["tarjetas"]["visitante"]["amarillas"]
    partido.tarjetas_rojas_visit = snap["tarjetas"]["visitante"]["rojas"]
    await db.flush()
    await _avanzar_ganador(db, partido)
    await _sync_estado_torneo(db, partido.categoria_id)
    # No hay avisos pendientes de un partido ya finalizado.
    try:
        from app.notificaciones.telegram_service import cancelar_avisos_partido
        await cancelar_avisos_partido(db, partido_id)
    except Exception:
        pass
    snap = await live_snapshot(db, partido_id)
    return {"resumen": _resumen_final(partido, snap), "snapshot": snap}

async def _sync_estado_torneo(db: AsyncSession, categoria_id: str, force: bool = False) -> None:
    """Mantiene torneos.estado al día: activo al primer resultado y finalizado
    cuando ya no queda ningún partido pendiente en el torneo."""
    from app.torneos.models import Torneo
    res = await db.execute(
        select(Rama.torneo_id).join(Categoria, Categoria.rama_id == Rama.id).where(Categoria.id == categoria_id)
    )
    torneo_id = res.scalar_one_or_none()
    if not torneo_id:
        return
    res = await db.execute(select(Torneo).where(Torneo.id == str(torneo_id)))
    torneo = res.scalar_one_or_none()
    if not torneo or (torneo.estado == "finalizado" and not force):
        return
    res = await db.execute(
        select(func.count(Partido.id), func.count(Partido.id).filter(Partido.estado == "finalizado"))
        .join(Categoria, Partido.categoria_id == Categoria.id)
        .join(Rama, Categoria.rama_id == Rama.id)
        .where(Rama.torneo_id == str(torneo_id))
    )
    total, finalizados = res.one()
    estado_nuevo = "finalizado" if total and finalizados == total else "activo"
    estado_anterior = torneo.estado
    torneo.estado = estado_nuevo
    await db.flush()
    if estado_nuevo == "finalizado" and estado_anterior != "finalizado":
        # Cierre deportivo: congela la posición final por atleta (módulo 4).
        from app.rankings.service import registrar_historial_clasificacion
        await registrar_historial_clasificacion(db, str(torneo_id))

def _resumen_final(partido: Partido, snap: dict) -> dict:
    return {
        "partido_id": partido.id,
        "estado": partido.estado,
        "ganador_id": partido.ganador_id,
        "sets": snap["sets"],
        "sets_ganados": snap["sets_ganados"],
        "finalizado_en": partido.finalizado_en.isoformat() if partido.finalizado_en else None,
    }
