"""Envio por Evolution API.

Barena solo conoce este contrato: POST /message/sendText/{instancia}.
La instancia de Evolution decide si sale por WhatsApp Web (Baileys) o por la
Cloud API oficial de Meta. Cambiar de modo no cambia este adaptador.
"""
from __future__ import annotations

import os

import httpx


class EvolutionError(RuntimeError):
    pass


def configurado() -> bool:
    return bool(
        os.getenv("EVOLUTION_API_URL")
        and os.getenv("EVOLUTION_API_KEY")
        and os.getenv("EVOLUTION_INSTANCE")
    )


async def enviar_texto(telefono: str, texto: str, *, cliente=None) -> None:
    if not configurado():
        raise EvolutionError("Falta EVOLUTION_API_URL, EVOLUTION_API_KEY o EVOLUTION_INSTANCE")

    base = os.getenv("EVOLUTION_API_URL", "").rstrip("/")
    instancia = os.getenv("EVOLUTION_INSTANCE", "")
    url = f"{base}/message/sendText/{instancia}"
    cuerpo = {"number": telefono.lstrip("+"), "text": texto}
    propio = cliente is None
    http = cliente or httpx.AsyncClient(timeout=15)

    try:
        respuesta = await http.post(
            url,
            headers={"apikey": os.getenv("EVOLUTION_API_KEY", "")},
            json=cuerpo,
        )
    except httpx.HTTPError as exc:
        raise EvolutionError(f"Evolution no respondio: {type(exc).__name__}") from exc
    finally:
        if propio:
            await http.aclose()

    if respuesta.status_code >= 300:
        raise EvolutionError(f"Evolution {respuesta.status_code}: {respuesta.text[:300]}")
