from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.predicciones import service
from app.shared.database import get_db
from app.shared.security import get_current_user

router = APIRouter(prefix="/predicciones", tags=["predicciones"])


def _out(data) -> dict:
    return {"success": True, "data": data, "error": None}


@router.get("/torneos", response_model=dict)
async def torneos(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return _out(await service.listar_torneos(db, user))


@router.get("/partido/{partido_id}", response_model=dict)
async def partido(partido_id: str, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return _out(await service.predecir_partido(db, partido_id))


@router.get("/{torneo_id}/resumen", response_model=dict)
async def resumen(torneo_id: str, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return _out(await service.resumen_torneo(db, torneo_id, user))


@router.get("/{torneo_id}/partidos", response_model=dict)
async def partidos(
    torneo_id: str,
    categoria_id: str | None = Query(default=None),
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return _out(await service.partidos_torneo(db, torneo_id, user, categoria_id))
