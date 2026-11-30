from uuid import UUID as _UUID
from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.shared.database import get_db
from app.shared.security import get_current_user
from app.shared.errors import AppError, NotFound, Forbidden, BadRequest
from app.torneos.schemas import CategoriaIn, CategoriaUpdate, RamaIn, RamaUpdate, TorneoCreate, TorneoUpdate, VisibilidadUpdate, JuezVincularIn, JuezRolIn, ComunicarIn, ClasificacionIn
from app.torneos.service import create_categoria, create_rama, delete_categoria, delete_rama, create_torneo, delete_torneo, get_torneo_detail, list_torneos, list_torneos_publicos, list_mis_torneos, update_categoria, update_rama, update_torneo, update_visibilidad, get_public_by_slug, get_torneo_publico, requiere_visibilidad, listar_jueces, vincular_juez, desvincular_juez, asignar_rol_juez, buscar_usuarios_jueces, get_tablero, list_amonestaciones_torneo, get_inscripciones, get_deportistas, comunicar
from app.torneos.models import Torneo, Grupo
from app.torneos.en_vivo import get_centro_en_vivo
from app.torneos.clasificacion import get_clasificacion, guardar_clasificacion
from app.equipos.service import list_equipos
from app.partidos.service import list_partidos_detalle

def _validate_uuid(value: str, field: str = "id"):
    try:
        _UUID(value)
    except ValueError:
        raise BadRequest("INVALID_UUID", f"{field} inválido")

router = APIRouter(prefix="/torneos", tags=["torneos"])
public_router = APIRouter(prefix="/public", tags=["public"])

@router.post("", status_code=201, response_model=dict)
async def crear_torneo(body: TorneoCreate, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    result = await create_torneo(db, user.id, body)
    torneo = result["torneo"]
    return {"success": True, "data": {"id": torneo.id, "slug": torneo.slug, "nombre": torneo.nombre, "organizador_id": torneo.organizador_id}, "error": None}

@router.get("", response_model=dict)
async def listar_torneos(request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    is_super = "super_admin" in getattr(request.state, "roles", [])
    is_org = "organizador" in getattr(request.state, "roles", [])
    torneos = await list_torneos(db, user.id, is_super, is_org)
    data = [{"id": t.id, "nombre": t.nombre, "slug": t.slug, "estado": t.estado, "publico": t.publico, "ciudad": t.ciudad, "imagen_url": (t.config_visibilidad or {}).get("imagen_url")} for t in torneos]
    return {"success": True, "data": data, "error": None}

@router.get("/mis-torneos", response_model=dict)
async def mis_torneos(request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    is_super = "super_admin" in getattr(request.state, "roles", [])
    data = await list_mis_torneos(db, None if is_super else user.id)
    return {"success": True, "data": data, "error": None}

@router.get("/{torneo_id}/clasificacion", response_model=dict)
async def obtener_clasificacion(torneo_id: str, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _validate_uuid(torneo_id, "torneo_id")
    res = await db.execute(select(Torneo).where(Torneo.id == torneo_id))
    torneo = res.scalar_one_or_none()
    if not torneo:
        raise NotFound("TORNEO_NOT_FOUND", "Torneo no existe", {"id": torneo_id})
    is_super = "super_admin" in getattr(request.state, "roles", [])
    is_org = "organizador" in getattr(request.state, "roles", [])
    if not is_super and not is_org:
        raise Forbidden("Solo el organizador puede ver esta configuración")
    return {"success": True, "data": get_clasificacion(torneo), "error": None}

@router.put("/{torneo_id}/clasificacion", response_model=dict)
async def actualizar_clasificacion(torneo_id: str, body: ClasificacionIn, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _validate_uuid(torneo_id, "torneo_id")
    res = await db.execute(select(Torneo).where(Torneo.id == torneo_id))
    torneo = res.scalar_one_or_none()
    if not torneo:
        raise NotFound("TORNEO_NOT_FOUND", "Torneo no existe", {"id": torneo_id})
    is_super = "super_admin" in getattr(request.state, "roles", [])
    is_org = "organizador" in getattr(request.state, "roles", [])
    if not is_super and not is_org:
        raise Forbidden("No eres organizador de este torneo")
    data = await guardar_clasificacion(db, torneo, user.id, body.criterios, body.puntos.model_dump())
    return {"success": True, "data": data, "error": None}

@router.get("/jueces/buscar", response_model=dict)
async def buscar_jueces(q: str = "", request: Request = None, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    roles = getattr(request.state, "roles", []) if request else []
    if "super_admin" not in roles and "organizador" not in roles:
        raise Forbidden("Solo el organizador puede buscar jueces")
    return {"success": True, "data": await buscar_usuarios_jueces(db, q), "error": None}

@router.get("/{torneo_id}/jueces", response_model=dict)
async def jueces_torneo(torneo_id: str, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _validate_uuid(torneo_id, "torneo_id")
    is_super = "super_admin" in getattr(request.state, "roles", [])
    is_org = "organizador" in getattr(request.state, "roles", [])
    return {"success": True, "data": await listar_jueces(db, torneo_id, user.id, is_super, is_org), "error": None}

@router.post("/{torneo_id}/jueces", status_code=201, response_model=dict)
async def vincular_juez_torneo(torneo_id: str, body: JuezVincularIn, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _validate_uuid(torneo_id, "torneo_id")
    is_super = "super_admin" in getattr(request.state, "roles", [])
    is_org = "organizador" in getattr(request.state, "roles", [])
    data = await vincular_juez(db, torneo_id, body.email, user.id, is_super, is_org, body.rol)
    return {"success": True, "data": data, "error": None}

@router.put("/{torneo_id}/jueces/{user_id}", response_model=dict)
async def rol_juez_torneo(torneo_id: str, user_id: str, body: JuezRolIn, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _validate_uuid(torneo_id, "torneo_id")
    _validate_uuid(user_id, "user_id")
    is_super = "super_admin" in getattr(request.state, "roles", [])
    is_org = "organizador" in getattr(request.state, "roles", [])
    data = await asignar_rol_juez(db, torneo_id, user_id, body.rol, user.id, is_super, is_org)
    return {"success": True, "data": data, "error": None}

@router.delete("/{torneo_id}/jueces/{user_id}", response_model=dict)
async def desvincular_juez_torneo(torneo_id: str, user_id: str, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _validate_uuid(torneo_id, "torneo_id")
    _validate_uuid(user_id, "user_id")
    is_super = "super_admin" in getattr(request.state, "roles", [])
    is_org = "organizador" in getattr(request.state, "roles", [])
    data = await desvincular_juez(db, torneo_id, user_id, user.id, is_super, is_org)
    return {"success": True, "data": data, "error": None}

@router.get("/{torneo_id}/tablero", response_model=dict)
async def tablero_torneo(torneo_id: str, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _validate_uuid(torneo_id, "torneo_id")
    is_super = "super_admin" in getattr(request.state, "roles", [])
    is_org = "organizador" in getattr(request.state, "roles", [])
    return {"success": True, "data": await get_tablero(db, torneo_id, user.id, is_super, is_org), "error": None}

@router.get("/{torneo_id}/amonestaciones", response_model=dict)
async def amonestaciones_torneo(torneo_id: str, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db),
                                tipo: str | None = None, partido_id: str | None = None, q: str | None = None):
    _validate_uuid(torneo_id, "torneo_id")
    if partido_id:
        _validate_uuid(partido_id, "partido_id")
    is_super = "super_admin" in getattr(request.state, "roles", [])
    is_org = "organizador" in getattr(request.state, "roles", [])
    return {"success": True, "data": await list_amonestaciones_torneo(db, torneo_id, user.id, is_super, is_org, tipo, partido_id, q), "error": None}

@router.get("/{torneo_id}/inscripciones", response_model=dict)
async def inscripciones_torneo(torneo_id: str, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _validate_uuid(torneo_id, "torneo_id")
    is_super = "super_admin" in getattr(request.state, "roles", [])
    is_org = "organizador" in getattr(request.state, "roles", [])
    return {"success": True, "data": await get_inscripciones(db, torneo_id, user.id, is_super, is_org), "error": None}

@router.get("/{torneo_id}/deportistas", response_model=dict)
async def deportistas_torneo(torneo_id: str, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _validate_uuid(torneo_id, "torneo_id")
    is_super = "super_admin" in getattr(request.state, "roles", [])
    is_org = "organizador" in getattr(request.state, "roles", [])
    return {"success": True, "data": await get_deportistas(db, torneo_id, user.id, is_super, is_org), "error": None}

@router.post("/{torneo_id}/comunicar", response_model=dict)
async def comunicar_torneo(torneo_id: str, body: ComunicarIn, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _validate_uuid(torneo_id, "torneo_id")
    is_super = "super_admin" in getattr(request.state, "roles", [])
    is_org = "organizador" in getattr(request.state, "roles", [])
    return {"success": True, "data": await comunicar(db, torneo_id, user.id, is_super, is_org, body.destino, body.titulo, body.mensaje, getattr(body, "idempotencia_key", None)), "error": None}

@router.get("/{torneo_id}", response_model=dict)
async def detalle_torneo(torneo_id: str, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _validate_uuid(torneo_id, "torneo_id")
    # check ownership via RLS-like logic
    is_super = "super_admin" in getattr(request.state, "roles", [])
    is_org = "organizador" in getattr(request.state, "roles", [])
    # fetch
    result = await get_torneo_detail(db, torneo_id)
    torneo = result["torneo"]
    if torneo.organizador_id != user.id and not is_super and not is_org:
        # allow if public? detail should be allowed for public even if not owner
        if not torneo.publico:
            raise Forbidden("No tienes permiso para ver este torneo")
    # organizador puede ver cualquier torneo (público o privado) para editar
    ramas_data = []
    for rama, cats in result["ramas"]:
        ramas_data.append({"id": rama.id, "tipo": rama.tipo, "nombre_custom": rama.nombre_custom, "categorias": [{"id": c.id, "nombre": c.nombre, "formato": c.formato, "equipos_x_grupo": c.equipos_x_grupo, "avance_x_grupo": c.avance_x_grupo, "clasificados": getattr(c, "clasificados", None), "criterio_emparejamiento": getattr(c, "criterio_emparejamiento", "directo"), "reglas_partido": getattr(c, "reglas_partido", None) or {}, "clasificacion": getattr(c, "clasificacion", "grupos"), "ranking_general_enabled": getattr(c, "ranking_general_enabled", True), "bracket_tipo": getattr(c, "bracket_tipo", "general"), "diferencia_dos_puntos": getattr(c, "diferencia_dos_puntos", True), "sets_x_partido": c.sets_x_partido, "puntos_x_set": c.puntos_x_set, "criterio_clasif": getattr(c, "criterio_clasif", "PTS>SF>CP>JL")} for c in cats]})
    return {"success": True, "data": {"torneo": {"id": torneo.id, "nombre": torneo.nombre, "slug": torneo.slug, "deporte_id": torneo.deporte_id, "organizador_id": torneo.organizador_id, "fecha_inicio": str(torneo.fecha_inicio) if torneo.fecha_inicio else None, "fecha_fin": str(torneo.fecha_fin) if torneo.fecha_fin else None, "sede": torneo.sede, "ciudad": torneo.ciudad, "estado": torneo.estado, "publico": torneo.publico, "config_visibilidad": torneo.config_visibilidad, "imagen_url": (torneo.config_visibilidad or {}).get("imagen_url")}, "ramas": ramas_data}, "error": None}

@router.patch("/{torneo_id}/visibilidad", response_model=dict)
async def patch_visibilidad(torneo_id: str, body: VisibilidadUpdate, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _validate_uuid(torneo_id, "torneo_id")
    is_super = "super_admin" in getattr(request.state, "roles", [])
    is_org = "organizador" in getattr(request.state, "roles", [])
    # verify owner - cualquier organizador puede editar
    res = await db.execute(select(Torneo).where(Torneo.id == torneo_id))
    torneo = res.scalar_one_or_none()
    if not torneo:
        raise NotFound("TORNEO_NOT_FOUND", "Torneo no existe", {"id": torneo_id})
    if not is_super and not is_org:
        raise Forbidden("No eres organizador de este torneo")
    updated = await update_visibilidad(db, torneo_id, body)
    return {"success": True, "data": {"id": updated.id, "config_visibilidad": updated.config_visibilidad, "publico": updated.publico}, "error": None}

@router.patch("/{torneo_id}", response_model=dict)
async def actualizar_torneo(torneo_id: str, body: TorneoUpdate, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _validate_uuid(torneo_id, "torneo_id")
    is_super = "super_admin" in getattr(request.state, "roles", [])
    is_org = "organizador" in getattr(request.state, "roles", [])
    res = await db.execute(select(Torneo).where(Torneo.id == torneo_id))
    torneo = res.scalar_one_or_none()
    if not torneo:
        raise NotFound("TORNEO_NOT_FOUND", "Torneo no existe", {"id": torneo_id})
    if not is_super and not is_org:
        raise Forbidden("No eres organizador de este torneo")
    updated = await update_torneo(db, torneo_id, body)
    return {"success": True, "data": {"id": updated.id, "nombre": updated.nombre, "slug": updated.slug, "sede": updated.sede, "ciudad": updated.ciudad, "fecha_inicio": str(updated.fecha_inicio) if updated.fecha_inicio else None, "fecha_fin": str(updated.fecha_fin) if updated.fecha_fin else None, "publico": updated.publico, "estado": updated.estado}, "error": None}

@router.delete("/{torneo_id}", response_model=dict)
async def eliminar_torneo(torneo_id: str, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _validate_uuid(torneo_id, "torneo_id")
    is_super = "super_admin" in getattr(request.state, "roles", [])
    is_org = "organizador" in getattr(request.state, "roles", [])
    if not is_super and not is_org:
        raise Forbidden("No eres organizador")
    res = await db.execute(select(Torneo).where(Torneo.id == torneo_id))
    torneo = res.scalar_one_or_none()
    if not torneo:
        raise NotFound("TORNEO_NOT_FOUND", "Torneo no existe", {"id": torneo_id})
    await delete_torneo(db, torneo_id)
    return {"success": True, "data": {"deleted": True}, "error": None}

# ---------- Ramas ----------
@router.post("/{torneo_id}/ramas", status_code=201, response_model=dict)
async def crear_rama(torneo_id: str, body: RamaIn, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _validate_uuid(torneo_id, "torneo_id")
    is_super = "super_admin" in getattr(request.state, "roles", [])
    is_org = "organizador" in getattr(request.state, "roles", [])
    res = await db.execute(select(Torneo).where(Torneo.id == torneo_id))
    torneo = res.scalar_one_or_none()
    if not torneo:
        raise NotFound("TORNEO_NOT_FOUND", "Torneo no existe", {"id": torneo_id})
    if not is_super and not is_org:
        raise Forbidden("No eres organizador de este torneo")
    rama = await create_rama(db, torneo_id, body)
    return {"success": True, "data": {"id": rama.id, "tipo": rama.tipo, "nombre_custom": rama.nombre_custom, "activa": rama.activa}, "error": None}

@router.patch("/ramas/{rama_id}", response_model=dict)
async def actualizar_rama(rama_id: str, body: RamaUpdate, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _validate_uuid(rama_id, "rama_id")
    is_super = "super_admin" in getattr(request.state, "roles", [])
    is_org = "organizador" in getattr(request.state, "roles", [])
    from app.torneos.models import Rama
    res = await db.execute(select(Rama).where(Rama.id == rama_id))
    rama = res.scalar_one_or_none()
    if not rama:
        raise NotFound("RAMA_NOT_FOUND", "Rama no existe", {"id": rama_id})
    res2 = await db.execute(select(Torneo).where(Torneo.id == rama.torneo_id))
    torneo = res2.scalar_one_or_none()
    if not torneo or (not is_super and not is_org):
        raise Forbidden("No eres organizador de este torneo")
    updated = await update_rama(db, rama_id, body)
    return {"success": True, "data": {"id": updated.id, "tipo": updated.tipo, "nombre_custom": updated.nombre_custom, "activa": updated.activa}, "error": None}

@router.delete("/ramas/{rama_id}", response_model=dict)
async def eliminar_rama(rama_id: str, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _validate_uuid(rama_id, "rama_id")
    is_super = "super_admin" in getattr(request.state, "roles", [])
    is_org = "organizador" in getattr(request.state, "roles", [])
    from app.torneos.models import Rama
    res = await db.execute(select(Rama).where(Rama.id == rama_id))
    rama = res.scalar_one_or_none()
    if not rama:
        raise NotFound("RAMA_NOT_FOUND", "Rama no existe", {"id": rama_id})
    res2 = await db.execute(select(Torneo).where(Torneo.id == rama.torneo_id))
    torneo = res2.scalar_one_or_none()
    if not torneo or (not is_super and not is_org):
        raise Forbidden("No eres organizador de este torneo")
    await delete_rama(db, rama_id)
    return {"success": True, "data": {"deleted": True}, "error": None}

# ---------- Categorias ----------
@router.post("/ramas/{rama_id}/categorias", status_code=201, response_model=dict)
async def crear_categoria(rama_id: str, body: CategoriaIn, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _validate_uuid(rama_id, "rama_id")
    is_super = "super_admin" in getattr(request.state, "roles", [])
    is_org = "organizador" in getattr(request.state, "roles", [])
    from app.torneos.models import Rama
    res = await db.execute(select(Rama).where(Rama.id == rama_id))
    rama = res.scalar_one_or_none()
    if not rama:
        raise NotFound("RAMA_NOT_FOUND", "Rama no existe", {"id": rama_id})
    res2 = await db.execute(select(Torneo).where(Torneo.id == rama.torneo_id))
    torneo = res2.scalar_one_or_none()
    if not torneo or (not is_super and not is_org):
        raise Forbidden("No eres organizador de este torneo")
    cat = await create_categoria(db, rama_id, body)
    return {"success": True, "data": {"id": cat.id, "nombre": cat.nombre, "formato": cat.formato}, "error": None}

@router.patch("/categorias/{categoria_id}", response_model=dict)
async def actualizar_categoria(categoria_id: str, body: CategoriaUpdate, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _validate_uuid(categoria_id, "categoria_id")
    is_super = "super_admin" in getattr(request.state, "roles", [])
    is_org = "organizador" in getattr(request.state, "roles", [])
    from app.torneos.models import Categoria, Rama
    res = await db.execute(select(Categoria).where(Categoria.id == categoria_id))
    cat = res.scalar_one_or_none()
    if not cat:
        raise NotFound("CATEGORIA_NOT_FOUND", "Categoría no existe", {"id": categoria_id})
    res2 = await db.execute(select(Rama).where(Rama.id == cat.rama_id))
    rama = res2.scalar_one_or_none()
    res3 = await db.execute(select(Torneo).where(Torneo.id == rama.torneo_id)) if rama else None
    torneo = res3.scalar_one_or_none() if res3 else None
    if not torneo or (not is_super and not is_org):
        raise Forbidden("No eres organizador de este torneo")
    updated = await update_categoria(db, categoria_id, body)
    return {"success": True, "data": {"id": updated.id, "nombre": updated.nombre, "formato": updated.formato, "equipos_x_grupo": updated.equipos_x_grupo}, "error": None}

@router.delete("/categorias/{categoria_id}", response_model=dict)
async def eliminar_categoria(categoria_id: str, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _validate_uuid(categoria_id, "categoria_id")
    is_super = "super_admin" in getattr(request.state, "roles", [])
    is_org = "organizador" in getattr(request.state, "roles", [])
    from app.torneos.models import Categoria, Rama
    res = await db.execute(select(Categoria).where(Categoria.id == categoria_id))
    cat = res.scalar_one_or_none()
    if not cat:
        raise NotFound("CATEGORIA_NOT_FOUND", "Categoría no existe", {"id": categoria_id})
    res2 = await db.execute(select(Rama).where(Rama.id == cat.rama_id))
    rama = res2.scalar_one_or_none()
    res3 = await db.execute(select(Torneo).where(Torneo.id == rama.torneo_id)) if rama else None
    torneo = res3.scalar_one_or_none() if res3 else None
    if not torneo or (not is_super and not is_org):
        raise Forbidden("No eres organizador de este torneo")
    await delete_categoria(db, categoria_id)
    return {"success": True, "data": {"deleted": True}, "error": None}



@router.patch("/{torneo_id}/publicar-fixture", response_model=dict)
async def publicar_fixture(torneo_id: str, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    # shortcut to set fixture_visible true
    return await patch_visibilidad(torneo_id, VisibilidadUpdate(fixture_visible=True), request, user, db)

@public_router.get("/torneos", response_model=dict)
async def listar_public_torneos(db: AsyncSession = Depends(get_db)):
    data = await list_torneos_publicos(db)
    return {"success": True, "data": data, "error": None}

@public_router.get("/torneos/{torneo_id}/en-vivo", response_model=dict)
async def centro_en_vivo_public(torneo_id: str, db: AsyncSession = Depends(get_db)):
    """Centro público de seguimiento en vivo. Acepta UUID o slug y es solo lectura."""
    return {"success": True, "data": await get_centro_en_vivo(db, torneo_id), "error": None}

@public_router.get("/torneos/{torneo_id}", response_model=dict)
async def detalle_public_torneo(torneo_id: str, db: AsyncSession = Depends(get_db)):
    _validate_uuid(torneo_id, "torneo_id")
    result = await get_torneo_detail(db, torneo_id)
    torneo = result["torneo"]
    if not torneo.publico:
        raise NotFound("TORNEO_NOT_PUBLIC", "Torneo no es público", {"id": torneo_id})
    ramas_data = [{"id": r.id, "tipo": r.tipo, "nombre_custom": r.nombre_custom, "categorias": [{"id": c.id, "nombre": c.nombre, "formato": c.formato, "equipos_x_grupo": c.equipos_x_grupo, "avance_x_grupo": c.avance_x_grupo, "clasificados": getattr(c, "clasificados", None), "criterio_emparejamiento": getattr(c, "criterio_emparejamiento", "directo"), "reglas_partido": getattr(c, "reglas_partido", None) or {}, "clasificacion": getattr(c, "clasificacion", "grupos"), "bracket_tipo": getattr(c, "bracket_tipo", "general"), "sets_x_partido": c.sets_x_partido, "puntos_x_set": c.puntos_x_set, "diferencia_dos_puntos": getattr(c, "diferencia_dos_puntos", True), "ranking_general_enabled": getattr(c, "ranking_general_enabled", True)} for c in cats]} for r, cats in result["ramas"]]
    return {"success": True, "data": {"torneo": {"id": torneo.id, "nombre": torneo.nombre, "slug": torneo.slug, "sede": torneo.sede, "ciudad": torneo.ciudad, "fecha_inicio": str(torneo.fecha_inicio) if torneo.fecha_inicio else None, "fecha_fin": str(torneo.fecha_fin) if torneo.fecha_fin else None, "estado": torneo.estado, "publico": torneo.publico, "config_visibilidad": torneo.config_visibilidad, "imagen_url": (torneo.config_visibilidad or {}).get("imagen_url")}, "ramas": ramas_data}, "error": None}

@public_router.get("/torneos/{torneo_id}/equipos", response_model=dict)
async def equipos_public_torneo(torneo_id: str, categoria_id: str = None, db: AsyncSession = Depends(get_db)):
    _validate_uuid(torneo_id, "torneo_id")
    await get_torneo_publico(db, torneo_id)
    equipos = await list_equipos(db, torneo_id, categoria_id, None, "aprobado")
    return {"success": True, "data": [{"id": e.id, "nombre": e.nombre, "categoria_id": e.categoria_id, "grupo_id": e.grupo_id, "estado": e.estado, "seed": e.seed} for e in equipos], "error": None}


@public_router.get("/torneos/{torneo_id}/partidos", response_model=dict)
async def partidos_public_torneo(torneo_id: str, categoria_id: str = None, grupo_id: str = None, fase: str = None, bracket_tipo: str = None, db: AsyncSession = Depends(get_db)):
    _validate_uuid(torneo_id, "torneo_id")
    torneo = await get_torneo_publico(db, torneo_id)
    requiere_visibilidad(torneo, "fixture_visible")
    data = await list_partidos_detalle(db, torneo_id, categoria_id, grupo_id, fase, bracket_tipo)
    return {"success": True, "data": data, "error": None}


@public_router.get("/torneos/{torneo_id}/grupos", response_model=dict)
async def grupos_public_torneo(torneo_id: str, categoria_id: str = None, db: AsyncSession = Depends(get_db)):
    from app.torneos.models import Rama, Categoria
    _validate_uuid(torneo_id, "torneo_id")
    torneo = await get_torneo_publico(db, torneo_id)
    requiere_visibilidad(torneo, "grupos_visible", "fixture_visible", "posiciones_visible")
    query = select(Grupo).join(Categoria, Grupo.categoria_id == Categoria.id).join(Rama, Categoria.rama_id == Rama.id).where(Rama.torneo_id == torneo_id)
    if categoria_id:
        query = query.where(Grupo.categoria_id == categoria_id)
    res = await db.execute(query.order_by(Grupo.categoria_id, Grupo.orden))
    return {"success": True, "data": [{"id": g.id, "nombre": g.nombre, "orden": g.orden, "categoria_id": g.categoria_id} for g in res.scalars()], "error": None}


@public_router.get("/torneo/{slug}", response_model=dict)
async def public_torneo(slug: str, db: AsyncSession = Depends(get_db)):
    torneo = await get_public_by_slug(db, slug)
    # also fetch ramas for public
    result = await get_torneo_detail(db, torneo.id)
    ramas_data = [{"id": r.id, "tipo": r.tipo, "categorias": [{"id": c.id, "nombre": c.nombre, "formato": c.formato} for c in cats]} for r, cats in result["ramas"]]
    return {"success": True, "data": {"torneo": {"id": torneo.id, "nombre": torneo.nombre, "slug": torneo.slug, "sede": torneo.sede, "ciudad": torneo.ciudad, "fecha_inicio": str(torneo.fecha_inicio) if torneo.fecha_inicio else None, "imagen_url": (torneo.config_visibilidad or {}).get("imagen_url")}, "ramas": ramas_data}, "error": None}
