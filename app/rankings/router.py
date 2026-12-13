from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.database import get_db
from app.shared.security import get_optional_user
from app.shared.errors import NotFound, Forbidden
from app.rankings.engine import (
    compute_group_ranking,
    compute_group_rankings,
    compute_general_rankings,
    compute_tournament_rankings,
)
from app.rankings.service import global_ranking, registrar_historial_clasificacion
from app.torneos.models import Grupo, Rama, Categoria, Torneo
from app.torneos.service import requiere_visibilidad
from sqlalchemy import text

router = APIRouter(prefix="/rankings", tags=["rankings"])
categoria_router = APIRouter(prefix="/categorias/{categoria_id}/rankings", tags=["rankings"])
torneo_router = APIRouter(prefix="/torneos/{torneo_id}/rankings", tags=["rankings"])
global_router = APIRouter(prefix="/public/rankings", tags=["rankings"])


async def _torneo_de_categoria(db: AsyncSession, categoria_id: str):
    res = await db.execute(select(Rama.torneo_id).join(Categoria, Categoria.rama_id == Rama.id).where(Categoria.id == categoria_id))
    return res.scalar_one_or_none()


async def _torneo_de_grupo(db: AsyncSession, grupo_id: str):
    res = await db.execute(
        select(Rama.torneo_id)
        .join(Categoria, Categoria.rama_id == Rama.id)
        .join(Grupo, Grupo.categoria_id == Categoria.id)
        .where(Grupo.id == grupo_id)
    )
    return res.scalar_one_or_none()


async def _exigir_posiciones(db: AsyncSession, torneo_id, user, roles=()) -> None:
    if not torneo_id:
        return
    res = await db.execute(select(Torneo).where(Torneo.id == torneo_id))
    torneo = res.scalar_one_or_none()
    if user is not None and ("super_admin" in roles or (torneo and str(torneo.organizador_id) == str(user.id))):
        return
    if not torneo or not torneo.publico:
        raise NotFound("TORNEO_NOT_PUBLIC", "Torneo no es público o no existe", {"id": str(torneo_id)})
    requiere_visibilidad(torneo, "posiciones_visible", "ranking_visible")


@router.get("/grupo/{grupo_id}", response_model=dict)
async def grupo(grupo_id: str, request: Request, user=Depends(get_optional_user), db: AsyncSession = Depends(get_db)):
    torneo_id = await _torneo_de_grupo(db, grupo_id)
    await _exigir_posiciones(db, torneo_id, user, getattr(request.state, "roles", []))
    data = await compute_group_ranking(db, grupo_id)
    return {"success": True, "data": data, "error": None}


@categoria_router.get("/grupo", response_model=dict)
async def categoria_grupo(categoria_id: str, request: Request, user=Depends(get_optional_user), db: AsyncSession = Depends(get_db)):
    await _exigir_posiciones(db, await _torneo_de_categoria(db, categoria_id), user, getattr(request.state, "roles", []))
    data = await compute_group_rankings(db, categoria_id)
    return {"success": True, "data": data, "error": None}


@categoria_router.get("/general", response_model=dict)
async def general(categoria_id: str, request: Request, user=Depends(get_optional_user), db: AsyncSession = Depends(get_db)):
    torneo_id = await _torneo_de_categoria(db, categoria_id)
    await _exigir_posiciones(db, torneo_id, user, getattr(request.state, "roles", []))
    data = await compute_general_rankings(db, categoria_id)
    return {"success": True, "data": data, "error": None}


@torneo_router.get("", response_model=dict)
async def torneo_rankings(torneo_id: str, request: Request, user=Depends(get_optional_user), db: AsyncSession = Depends(get_db)):
    await _exigir_posiciones(db, torneo_id, user, getattr(request.state, "roles", []))
    data = await compute_tournament_rankings(db, torneo_id)
    return {"success": True, "data": data, "error": None}


@global_router.get("", response_model=dict)
async def global_public_ranking(user=Depends(get_optional_user), db: AsyncSession = Depends(get_db)):
    """Ranking global público. Sin sesión, el top 10 viaja enmascarado
    (sin nombres, puntos, ciudades ni IDs) para que no sea visible
    en la red ni en la consola del navegador."""
    data = await global_ranking(db)
    if user is None:
        data = [
            {**row, "equipo_id": None, "nombre": None, "ciudad": None,
             "pts": None, "torneos": None, "bloqueado": True}
            if row["posicion"] <= 10 else {**row, "bloqueado": False}
            for row in data
        ]
    else:
        data = [{**row, "bloqueado": False} for row in data]
    return {"success": True, "data": data, "error": None}


# ---------- Historial de clasificación (migración 019) ----------
@torneo_router.get("/historial", response_model=dict)
async def torneo_historial(torneo_id: str, request: Request, user=Depends(get_optional_user), db: AsyncSession = Depends(get_db)):
    """Posición final de cada atleta por categoría del torneo (clasificacion_historial).

    Lectura: organizador/super_admin del torneo, o público si el torneo es
    público y tiene posiciones_visible/ranking_visible.
    """
    await _exigir_posiciones(db, torneo_id, user, getattr(request.state, "roles", []))
    rows = (await db.execute(
        text("""
            SELECT ch.posicion, ch.criterio, ch.registrado_en,
                   a.nombre_completo AS atleta_nombre,
                   e.nombre AS equipo_nombre, e.ciudad AS equipo_ciudad,
                   c.nombre AS categoria_nombre
            FROM clasificacion_historial ch
            JOIN atletas a ON a.id = ch.atleta_id
            JOIN equipos e ON e.id = ch.equipo_id
            JOIN categorias c ON c.id = ch.categoria_id
            WHERE ch.torneo_id = :tid
            ORDER BY c.nombre, ch.posicion
        """), {"tid": torneo_id}
    )).all()
    data = [
        {
            "posicion": r[0],
            "criterio": r[1],
            "registrado_en": str(r[2]) if r[2] else None,
            "atleta": r[3],
            "equipo": r[4],
            "ciudad": r[5],
            "categoria": r[6],
        }
        for r in rows
    ]
    return {"success": True, "data": data, "error": None}


@torneo_router.post("/historial/recargar", response_model=dict)
async def torneo_historial_recargar(torneo_id: str, request: Request, user=Depends(get_optional_user), db: AsyncSession = Depends(get_db)):
    """Fuerza el recálculo y guardado del historial de clasificación del torneo.

    Escritura: solo organizador del torneo o super_admin. Útil para torneos
    ya finalizados antes de la migración 019 que no tienen historial.
    """
    roles = getattr(request.state, "roles", [])
    is_super = "super_admin" in roles
    if user is None:
        raise Forbidden("Debes iniciar sesión para recalcular el historial.")
    res = await db.execute(select(Torneo).where(Torneo.id == torneo_id))
    torneo = res.scalar_one_or_none()
    if not torneo or (not is_super and str(torneo.organizador_id) != str(user.id)):
        raise Forbidden("Solo el organizador del torneo o un super_admin puede recalcular el historial.")
    escritas = await registrar_historial_clasificacion(db, torneo_id)
    return {"success": True, "data": {"escritas": escritas}, "error": None}
