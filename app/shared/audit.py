"""Escritura en la tabla `auditoria` (DDL 001:273-285, sin ORM propio).

El backend entra como postgres y bypasea RLS, así que la policy
`is_super_admin()` solo limita la lectura vía PostgREST, no esta escritura.
"""
import json
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ACCIONES = ("CREATE", "UPDATE", "DELETE", "PUBLICAR", "APROBAR", "RECHAZAR")


async def registrar_auditoria(
    db: AsyncSession,
    user_id: str | None,
    accion: str,
    entidad: str,
    entidad_id: str | None,
    detalle: dict | None = None,
) -> None:
    if accion not in ACCIONES:
        raise ValueError(f"accion no permitida: {accion}")
    await db.execute(
        text(
            "INSERT INTO auditoria (user_id, accion, entidad, entidad_id, detalle) "
            "VALUES (:user_id, :accion, :entidad, :entidad_id, CAST(:detalle AS JSONB))"
        ),
        {
            "user_id": user_id,
            "accion": accion,
            "entidad": entidad,
            "entidad_id": entidad_id,
            "detalle": json.dumps(detalle or {}, ensure_ascii=False),
        },
    )
    await db.flush()
