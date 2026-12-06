from uuid import UUID
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.shared.database import get_db
from app.shared.security import get_current_user, require_roles
from app.shared.errors import AppError, BadRequest, NotFound, Forbidden
from app.partidos.models import Partido
from app.partidos.schemas import GenerarFixtureIn, AvanzarIn, IniciarIn, GrupoUpdate, PartidoCreate, PartidoUpdate, ProgramarIn, ResultadoIn, LiveEventoIn, WalkoverIn, CancelarIn
from app.partidos.service import actualizar_grupo, crear_partido_manual, actualizar_partido, eliminar_grupo, eliminar_partido, generar_fixture, generar_bracket_desde_ranking, programar_partido, registrar_resultado, list_partidos, list_partidos_detalle, list_mis_partidos, get_partido, live_snapshot, live_snapshot_public, live_evento, live_undo, iniciar_partido, finalizar_partido, borrar_partidos_fase_grupos, borrar_partidos_bracket, limpiar_resultados_fase_grupos, sincronizar_categoria, verify_juez_partido, registrar_walkover, cancelar_partido

router = APIRouter(prefix="/partidos", tags=["partidos"])
torneo_partidos_router = APIRouter(prefix="/torneos/{torneo_id}/partidos", tags=["partidos"])
categoria_fixture_router = APIRouter(prefix="/categorias/{categoria_id}", tags=["partidos"])

async def _verify_categoria_owner(db: AsyncSession, categoria_id: str, user_id: str, is_super: bool, is_org: bool = False):
    # shortcut: is_org se ignora; basta el rol para cross-tenant. La pertenencia se valida abajo.
    if is_super:
        return
    from app.torneos.models import Categoria, Rama, Torneo
    res = await db.execute(select(Categoria).where(Categoria.id == categoria_id))
    cat = res.scalar_one_or_none()
    if not cat:
        raise NotFound("CATEGORIA_NOT_FOUND", "Categoria no existe")
    res2 = await db.execute(select(Rama.torneo_id).where(Rama.id == cat.rama_id))
    torneo_id = res2.scalar_one_or_none()
    if not torneo_id:
        raise NotFound("TORNEO_NOT_FOUND", "Torneo no encontrado")
    res3 = await db.execute(select(Torneo).where(Torneo.id == torneo_id))
    torneo = res3.scalar_one_or_none()
    if not torneo or str(torneo.organizador_id) != str(user_id):
        raise Forbidden("No eres organizador de este torneo")

@categoria_fixture_router.get("/grupos", response_model=dict)
async def listar_grupos_categoria(categoria_id: str, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    # Los nombres/orden de grupo no son datos sensibles y son necesarios para
    # que atletas y jueces puedan filtrar el fixture. Las mutaciones siguen
    # protegidas por _verify_categoria_owner.
    from app.torneos.models import Grupo
    res = await db.execute(select(Grupo).where(Grupo.categoria_id == categoria_id).order_by(Grupo.orden))
    grupos = res.scalars().all()
    return {"success": True, "data": [{"id": g.id, "nombre": g.nombre, "orden": g.orden} for g in grupos], "error": None}

@categoria_fixture_router.post("/generar-fixture", response_model=dict)
async def generar(categoria_id: str, body: GenerarFixtureIn = None, request: Request = None, user=Depends(require_roles("organizador", "super_admin")), db: AsyncSession = Depends(get_db)):
    await _verify_categoria_owner(db, categoria_id, user.id, "super_admin" in getattr(request.state, "roles", []), "organizador" in getattr(request.state, "roles", []))
    partidos = await generar_fixture(db, categoria_id, body.bracket_tipo if body else None, body.crear_grupos if body else True, body.sincronizar_grupos if body else False)
    return {"success": True, "data": {"generados": len(partidos), "partidos": [{"id": p.id, "grupo_id": p.grupo_id, "local": p.equipo_local_id, "visit": p.equipo_visit_id, "bracket_tipo": p.bracket_tipo} for p in partidos]}, "error": None}

@categoria_fixture_router.patch("/grupos/{grupo_id}", response_model=dict)
async def actualizar_grupo_endpoint(categoria_id: str, grupo_id: str, body: GrupoUpdate, request: Request, user=Depends(require_roles("organizador", "super_admin")), db: AsyncSession = Depends(get_db)):
    await _verify_categoria_owner(db, categoria_id, user.id, "super_admin" in getattr(request.state, "roles", []), "organizador" in getattr(request.state, "roles", []))
    grupo = await actualizar_grupo(db, categoria_id, grupo_id, body.model_dump(exclude_unset=True))
    return {"success": True, "data": {"id": grupo.id, "nombre": grupo.nombre, "orden": grupo.orden}, "error": None}

@categoria_fixture_router.delete("/grupos/{grupo_id}", response_model=dict)
async def eliminar_grupo_endpoint(categoria_id: str, grupo_id: str, request: Request, user=Depends(require_roles("organizador", "super_admin")), db: AsyncSession = Depends(get_db)):
    await _verify_categoria_owner(db, categoria_id, user.id, "super_admin" in getattr(request.state, "roles", []), "organizador" in getattr(request.state, "roles", []))
    await eliminar_grupo(db, categoria_id, grupo_id)
    return {"success": True, "data": {"deleted": True}, "error": None}

@categoria_fixture_router.post("/avanzar-bracket", response_model=dict)
async def avanzar_bracket(categoria_id: str, body: AvanzarIn = None, request: Request = None, user=Depends(require_roles("organizador", "super_admin")), db: AsyncSession = Depends(get_db)):
    await _verify_categoria_owner(db, categoria_id, user.id, "super_admin" in getattr(request.state, "roles", []), "organizador" in getattr(request.state, "roles", []))
    partidos, pendientes_previos, reparacion = await generar_bracket_desde_ranking(db, categoria_id, (body.confirmar if body else False), (body.emparejamiento if body else None))
    return {"success": True, "data": {"generados": len(partidos), "ya_existia": pendientes_previos > 0, "reparado": reparacion is not None, "reparacion": reparacion, "partidos": [{"id": p.id, "fase": p.fase, "llave": p.llave, "local": p.equipo_local_id, "visit": p.equipo_visit_id, "bracket_tipo": p.bracket_tipo} for p in partidos]}, "error": None}

@categoria_fixture_router.post("/partidos/grupos/limpiar-resultados", response_model=dict)
async def limpiar_resultados_grupos(categoria_id: str, request: Request, user=Depends(require_roles("organizador", "super_admin")), db: AsyncSession = Depends(get_db)):
    await _verify_categoria_owner(db, categoria_id, user.id, "super_admin" in getattr(request.state, "roles", []), "organizador" in getattr(request.state, "roles", []))
    limpiados = await limpiar_resultados_fase_grupos(db, categoria_id)
    return {"success": True, "data": {"limpiados": limpiados}, "error": None}

@categoria_fixture_router.delete("/partidos/grupos", response_model=dict)
async def borrar_fase_grupos(categoria_id: str, request: Request, user=Depends(require_roles("organizador", "super_admin")), db: AsyncSession = Depends(get_db)):
    await _verify_categoria_owner(db, categoria_id, user.id, "super_admin" in getattr(request.state, "roles", []), "organizador" in getattr(request.state, "roles", []))
    borrados = await borrar_partidos_fase_grupos(db, categoria_id)
    return {"success": True, "data": {"borrados": borrados}, "error": None}

@categoria_fixture_router.delete("/partidos/bracket", response_model=dict)
async def borrar_bracket(categoria_id: str, request: Request, user=Depends(require_roles("organizador", "super_admin")), db: AsyncSession = Depends(get_db)):
    await _verify_categoria_owner(db, categoria_id, user.id, "super_admin" in getattr(request.state, "roles", []), "organizador" in getattr(request.state, "roles", []))
    borrados = await borrar_partidos_bracket(db, categoria_id)
    return {"success": True, "data": {"borrados": borrados}, "error": None}

@categoria_fixture_router.get("/bracket-estado", response_model=dict)
async def bracket_estado(categoria_id: str, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    from sqlalchemy import text as _text
    res = await db.execute(select(Partido).where(Partido.categoria_id == categoria_id, Partido.fase != "grupos"))
    elim = list(res.scalars().all())
    pend = sum(1 for p in elim if p.estado == "pendiente")
    hechas = sum(1 for p in elim if p.estado != "pendiente")
    snap = None
    try:
        r2 = await db.execute(_text("SELECT creada_en, criterio, clasificados, emparejamiento, filas FROM clasificacion_congelada WHERE categoria_id = CAST(:cid AS UUID) ORDER BY creada_en DESC LIMIT 1"), {"cid": categoria_id})
        row = r2.mappings().first()
        if row:
            snap = {"creada_en": row["creada_en"].isoformat() if row["creada_en"] else None, "criterio": row["criterio"], "clasificados": row["clasificados"], "emparejamiento": row["emparejamiento"], "filas": row["filas"]}
    except Exception:
        snap = None
    return {"success": True, "data": {"pendientes": pend, "con_resultado": hechas, "congelada": snap}, "error": None}

@categoria_fixture_router.post("/sincronizar", response_model=dict)
async def sincronizar(categoria_id: str, request: Request, user=Depends(require_roles("organizador", "super_admin")), db: AsyncSession = Depends(get_db)):
    await _verify_categoria_owner(db, categoria_id, user.id, "super_admin" in getattr(request.state, "roles", []), "organizador" in getattr(request.state, "roles", []))
    resumen = await sincronizar_categoria(db, categoria_id)
    return {"success": True, "data": resumen, "error": None}

@torneo_partidos_router.get("", response_model=dict)
async def listar(torneo_id: str, categoria_id: str = None, grupo_id: str = None, fase: str = None, bracket_tipo: str = None, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    data = await list_partidos_detalle(db, torneo_id, categoria_id, grupo_id, fase, bracket_tipo)
    return {"success": True, "data": data, "error": None}

@router.patch("/{partido_id}/programar", response_model=dict)
async def programar(partido_id: str, body: ProgramarIn, request: Request, user=Depends(require_roles("organizador", "juez_anotador", "super_admin")), db: AsyncSession = Depends(get_db)):
    await verify_juez_partido(db, partido_id, user.id, getattr(request.state, "roles", []))
    is_org = "organizador" in getattr(request.state, "roles", []) or "super_admin" in getattr(request.state, "roles", [])
    partido = await programar_partido(db, partido_id, body.cancha, body.fecha_hora, is_organizador=is_org)
    return {"success": True, "data": {"id": partido.id, "cancha": partido.cancha, "fecha_hora": partido.fecha_hora.isoformat() if partido.fecha_hora else None}, "error": None}

@router.post("/{partido_id}/walkover", response_model=dict)
async def walkover(partido_id: str, body: WalkoverIn, request: Request, user=Depends(require_roles("organizador", "super_admin")), db: AsyncSession = Depends(get_db)):
    await verify_juez_partido(db, partido_id, user.id, getattr(request.state, "roles", []))
    partido = await registrar_walkover(db, partido_id, body.equipo_no_presentado_id, body.confirmado, body.observaciones)
    return {"success": True, "data": {"id": partido.id, "estado": partido.estado, "ganador_id": partido.ganador_id, "resultado_tipo": partido.resultado_tipo}, "error": None}

@router.post("/{partido_id}/cancelar", response_model=dict)
async def cancelar(partido_id: str, body: CancelarIn, request: Request, user=Depends(require_roles("organizador", "super_admin")), db: AsyncSession = Depends(get_db)):
    await verify_juez_partido(db, partido_id, user.id, getattr(request.state, "roles", []))
    partido = await cancelar_partido(db, partido_id, body.motivo)
    return {"success": True, "data": {"id": partido.id, "estado": partido.estado, "resultado_tipo": partido.resultado_tipo}, "error": None}

@router.post("/{partido_id}/resultado", response_model=dict)
async def resultado(partido_id: str, body: ResultadoIn, request: Request, user=Depends(require_roles("juez_anotador", "organizador", "super_admin")), db: AsyncSession = Depends(get_db)):
    await verify_juez_partido(db, partido_id, user.id, getattr(request.state, "roles", []))
    sets = [{"numero_set": s.numero_set, "pts_local": s.pts_local, "pts_visitante": s.pts_visitante, "duracion_min": s.duracion_min} for s in body.sets]
    is_org = "organizador" in getattr(request.state, "roles", []) or "super_admin" in getattr(request.state, "roles", [])
    tarjetas = {
        "tarjetas_amarillas_local": body.tarjetas_amarillas_local,
        "tarjetas_rojas_local": body.tarjetas_rojas_local,
        "tarjetas_amarillas_visit": body.tarjetas_amarillas_visit,
        "tarjetas_rojas_visit": body.tarjetas_rojas_visit,
    }
    partido = await registrar_resultado(db, partido_id, sets, is_organizador=is_org, tarjetas=tarjetas, user_id=user.id)
    bracket_generado = False
    if partido.fase == "grupos":
        res_e = await db.execute(select(Partido.id).where(Partido.categoria_id == partido.categoria_id, Partido.fase != "grupos").limit(1))
        bracket_generado = res_e.scalar_one_or_none() is not None
    return {"success": True, "data": {"id": partido.id, "estado": partido.estado, "ganador_id": partido.ganador_id, "bracket_generado": bracket_generado}, "error": None}

@router.get("/juez/mis-partidos", response_model=dict)
async def mis_partidos(user=Depends(require_roles("juez_anotador", "organizador", "super_admin")), db: AsyncSession = Depends(get_db)):
    return {"success": True, "data": await list_mis_partidos(db, user.id), "error": None}

@router.get("/{partido_id}", response_model=dict)
async def detalle(partido_id: str, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    from app.torneos.models import Categoria
    partido, sets = await get_partido(db, partido_id)
    res_cat = await db.execute(select(Categoria).where(Categoria.id == partido.categoria_id))
    cat = res_cat.scalar_one_or_none()
    categoria = {
        "sets_x_partido": cat.sets_x_partido,
        "puntos_x_set": cat.puntos_x_set,
        "diferencia_dos_puntos": getattr(cat, "diferencia_dos_puntos", True),
    } if cat else None
    return {"success": True, "data": {"partido": {"id": partido.id, "estado": partido.estado, "ganador_id": partido.ganador_id, "local": partido.equipo_local_id, "visit": partido.equipo_visit_id, "cancha": partido.cancha, "observaciones": getattr(partido, "observaciones", None), "tarjetas_amarillas_local": partido.tarjetas_amarillas_local, "tarjetas_rojas_local": partido.tarjetas_rojas_local, "tarjetas_amarillas_visit": partido.tarjetas_amarillas_visit, "tarjetas_rojas_visit": partido.tarjetas_rojas_visit}, "categoria": categoria, "sets": [{"numero_set": s.numero_set, "pts_local": s.pts_local, "pts_visitante": s.pts_visitante, "ganador_id": s.ganador_id} for s in sets]}, "error": None}

@router.get("/{partido_id}/qr", response_model=dict)
async def qr(partido_id: str, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return {"success": True, "data": {"qr_url": f"/juez/partido/{partido_id}", "partido_id": partido_id}, "error": None}

LIVE_ROLES = ["juez_anotador", "organizador", "super_admin"]

@router.get("/{partido_id}/live", response_model=dict)
async def live_get(partido_id: str, request: Request, user=Depends(require_roles(*LIVE_ROLES)), db: AsyncSession = Depends(get_db)):
    await verify_juez_partido(db, partido_id, user.id, getattr(request.state, "roles", []))
    return {"success": True, "data": await live_snapshot(db, partido_id), "error": None}

@router.get("/{partido_id}/live/public", response_model=dict)
async def live_public(partido_id: str, db: AsyncSession = Depends(get_db)):
    try:
        UUID(partido_id)
    except ValueError:
        raise AppError(400, "PARTIDO_ID_INVALIDO", "partido_id debe ser un UUID válido", {"partido_id": partido_id})
    return {"success": True, "data": await live_snapshot_public(db, partido_id), "error": None}

@router.post("/{partido_id}/live", response_model=dict)
async def live_post(partido_id: str, body: LiveEventoIn, request: Request, user=Depends(require_roles(*LIVE_ROLES)), db: AsyncSession = Depends(get_db)):
    await verify_juez_partido(db, partido_id, user.id, getattr(request.state, "roles", []))
    return {"success": True, "data": await live_evento(db, partido_id, body), "error": None}

@router.post("/{partido_id}/live/undo", response_model=dict)
async def live_undo_endpoint(partido_id: str, request: Request, user=Depends(require_roles(*LIVE_ROLES)), db: AsyncSession = Depends(get_db)):
    await verify_juez_partido(db, partido_id, user.id, getattr(request.state, "roles", []))
    return {"success": True, "data": await live_undo(db, partido_id), "error": None}

@router.post("/{partido_id}/iniciar", response_model=dict)
async def iniciar(partido_id: str, body: IniciarIn, request: Request, user=Depends(require_roles(*LIVE_ROLES)), db: AsyncSession = Depends(get_db)):
    await verify_juez_partido(db, partido_id, user.id, getattr(request.state, "roles", []))
    return {"success": True, "data": await iniciar_partido(db, partido_id, body.sorteo_ganador_id, body.saque_equipo_id, body.saque_atleta_id, user.id, body.orden_local, body.orden_visitante), "error": None}

@router.post("/{partido_id}/finalizar", response_model=dict)
async def finalizar(partido_id: str, request: Request, user=Depends(require_roles(*LIVE_ROLES)), db: AsyncSession = Depends(get_db)):
    await verify_juez_partido(db, partido_id, user.id, getattr(request.state, "roles", []))
    return {"success": True, "data": await finalizar_partido(db, partido_id), "error": None}

class ObservacionesIn(BaseModel):
    observaciones: str = Field(max_length=2000)

@router.patch("/{partido_id}/observaciones", response_model=dict)
async def guardar_observaciones(partido_id: str, body: ObservacionesIn, request: Request, user=Depends(require_roles(*LIVE_ROLES)), db: AsyncSession = Depends(get_db)):
    await verify_juez_partido(db, partido_id, user.id, getattr(request.state, "roles", []))
    res = await db.execute(select(Partido).where(Partido.id == partido_id))
    partido = res.scalar_one_or_none()
    if not partido:
        raise NotFound("PARTIDO_NOT_FOUND", "Partido no existe", {"id": partido_id})
    partido.observaciones = body.observaciones.strip() or None
    await db.flush()
    return {"success": True, "data": {"id": partido.id, "observaciones": partido.observaciones}, "error": None}

@router.patch("/{partido_id}", response_model=dict)
async def actualizar(partido_id: str, body: PartidoUpdate, request: Request, user=Depends(require_roles("organizador", "super_admin")), db: AsyncSession = Depends(get_db)):
    await _verify_categoria_owner(db, (await db.execute(select(Partido.categoria_id).where(Partido.id == partido_id))).scalar_one_or_none() or "", user.id, "super_admin" in getattr(request.state, "roles", []), "organizador" in getattr(request.state, "roles", []))
    is_org = "organizador" in getattr(request.state, "roles", []) or "super_admin" in getattr(request.state, "roles", [])
    partido = await actualizar_partido(db, partido_id, body.model_dump(exclude_unset=True), is_organizador=is_org)
    return {"success": True, "data": {"id": partido.id, "grupo_id": partido.grupo_id, "fase": partido.fase, "bracket_tipo": partido.bracket_tipo}, "error": None}

@router.delete("/{partido_id}", response_model=dict)
async def eliminar(partido_id: str, request: Request, user=Depends(require_roles("organizador", "super_admin")), db: AsyncSession = Depends(get_db)):
    # verify owner via partido -> categoria
    res = await db.execute(select(Partido.categoria_id).where(Partido.id == partido_id))
    cat_id = res.scalar_one_or_none()
    if cat_id:
        await _verify_categoria_owner(db, cat_id, user.id, "super_admin" in getattr(request.state, "roles", []), "organizador" in getattr(request.state, "roles", []))
    is_org = "organizador" in getattr(request.state, "roles", []) or "super_admin" in getattr(request.state, "roles", [])
    await eliminar_partido(db, partido_id, is_organizador=is_org)
    return {"success": True, "data": {"deleted": True}, "error": None}

@categoria_fixture_router.post("/partidos", status_code=201, response_model=dict)
async def crear_manual(categoria_id: str, body: PartidoCreate, request: Request, user=Depends(require_roles("organizador", "super_admin")), db: AsyncSession = Depends(get_db)):
    await _verify_categoria_owner(db, categoria_id, user.id, "super_admin" in getattr(request.state, "roles", []), "organizador" in getattr(request.state, "roles", []))
    if str(body.categoria_id) != str(categoria_id):
        raise BadRequest("CATEGORIA_NO_COINCIDE", "La categoría del partido debe coincidir con la ruta")
    partido = await crear_partido_manual(db, body.model_dump())
    return {"success": True, "data": {"id": partido.id, "local": partido.equipo_local_id, "visit": partido.equipo_visit_id}, "error": None}
