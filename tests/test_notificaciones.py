"""Verificación de los 13 escenarios sin DB: usa un sustituto en memoria del sessionmaker."""
import asyncio
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from app.notificaciones import service
from app.notificaciones.router import _out


class FakeResult:
    def __init__(self, filas):
        self.filas = filas

    def scalar_one_or_none(self):
        return self.filas[0] if self.filas else None


class FakeSession:
    def __init__(self, almacen):
        self.almacen = almacen
        self.nuevos = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute(self, stmt):
        params = {str(v) for v in stmt.compile().params.values()}
        for n in self.almacen:
            if params == {str(n.user_id), str(n.evento_id)}:
                return FakeResult([n.id])
        return FakeResult([])

    def add(self, objeto):
        if getattr(objeto, "id", None) is None:
            objeto.id = f"n{len(self.almacen) + len(self.nuevos) + 1}"
        self.nuevos.append(objeto)

    async def commit(self):
        self.almacen.extend(self.nuevos)
        self.nuevos = []


@contextmanager
def almacen_falso():
    almacen = []
    with patch.object(service, "_session_factory", lambda: FakeSession(almacen)):
        yield almacen


def ctx_partido(**overrides):
    ctx = {
        "partido_id": "p1", "torneo_id": "t1", "torneo": "Circuito 2026", "categoria": "Mayor",
        "identificacion": "grupos 1", "fase": "grupos",
        "local_id": "e1", "visit_id": "e2", "local": "Dupla A", "visit": "Dupla B",
        "cancha": "Cancha 1", "fecha_hora": "2026-12-01T10:00:00+00:00", "juez": "Juez Uno",
        "estado": "pendiente", "resultado_tipo": None,
        "uids_local": ["u1", "u2"], "uids_visit": ["u3", "u4"],
        "version": "abc123",
        "campos": {"cancha": "Cancha 1", "fecha_hora": "2026-12-01T10:00:00+00:00",
                   "arbitro_id": "j1", "equipo_local_id": "e1", "equipo_visit_id": "e2",
                   "estado": "pendiente", "resultado_tipo": None},
    }
    ctx.update(overrides)
    return ctx


def ctx_equipo(estado="aprobado"):
    return {
        "equipo_id": "eq1", "equipo_nombre": "Dupla A", "torneo_id": "t1",
        "torneo": "Circuito 2026", "categoria": "Mayor", "estado": estado,
        "inscrito_en": "2026-11-30T09:00:00+00:00",
        "atletas": [{"user_id": "u1", "nombre": "Ana", "posicion": "titular"},
                    {"user_id": "u2", "nombre": "Luis", "posicion": "titular"}],
    }


class NotificacionesTest(unittest.TestCase):
    def test_01_inscripcion_confirmada(self):
        with almacen_falso() as almacen:
            self.assertEqual(asyncio.run(service.notificar_bienvenida(ctx_equipo())), 2)
            self.assertEqual({n.user_id for n in almacen}, {"u1", "u2"})
            self.assertEqual(almacen[0].titulo, "¡Bienvenido al torneo!")
            self.assertEqual(almacen[0].datos["dupla"], "Dupla A")

    def test_02_inscripcion_pendiente_no_envia(self):
        with almacen_falso() as almacen:
            self.assertEqual(asyncio.run(service.notificar_bienvenida(ctx_equipo("pendiente"))), 0)
            self.assertEqual(almacen, [])

    def test_03_comunicado_destinatarios(self):
        with almacen_falso() as almacen:
            n = asyncio.run(service.notificar_comunicado(
                "t1", "atletas", "Aviso", "Texto del comunicado", ["u1", "u2", "u1"],
                "pub-1", "2026-11-30T10:00:00+00:00"))
            self.assertEqual(n, 2)
            self.assertTrue(all(x.tipo == "comunicado" and x.importante for x in almacen))
            reintento = asyncio.run(service.notificar_comunicado(
                "t1", "atletas", "Aviso", "Texto del comunicado", ["u1"], "pub-1", "x"))
            self.assertEqual(reintento, 0)

    def test_04_programacion_ambas_duplas(self):
        with almacen_falso() as almacen:
            n = asyncio.run(service.notificar_partido(ctx_partido(), "match.scheduled"))
            self.assertEqual(n, 4)
            self.assertTrue(all(x.tipo == "proximo_partido" for x in almacen))
            self.assertIn("Dupla B", almacen[0].cuerpo)
            self.assertIn("Dupla A", almacen[2].cuerpo)

    def test_05_cambio_cancha(self):
        cambios = service.calcular_cambios({"cancha": "Cancha 1"}, {"cancha": "Cancha 2"})
        self.assertIn("cancha", cambios)
        with almacen_falso() as almacen:
            asyncio.run(service.notificar_partido(ctx_partido(), "match.updated", cambios))
            self.assertIn("Cancha: Cancha 1 → Cancha 2", almacen[0].cuerpo)

    def test_06_cambio_hora(self):
        cambios = service.calcular_cambios({"fecha_hora": "10:00"}, {"fecha_hora": "11:00"})
        with almacen_falso() as almacen:
            asyncio.run(service.notificar_partido(ctx_partido(), "match.updated", cambios))
            self.assertIn("Hora: 10:00 → 11:00", almacen[0].cuerpo)

    def test_07_asignacion_juez(self):
        with almacen_falso() as almacen:
            self.assertTrue(asyncio.run(service.notificar_juez(ctx_partido(), "j1", "Fase de grupos")))
            self.assertFalse(asyncio.run(service.notificar_juez(ctx_partido(), "j1", "Fase de grupos")))
            self.assertEqual(almacen[0].tipo, "asignacion")
            self.assertIn("j1", almacen[0].evento_id)

    def test_08_cancelado(self):
        with almacen_falso() as almacen:
            asyncio.run(service.notificar_partido(ctx_partido(), "match.cancelled", {}, {"motivo": "lluvia"}))
            self.assertEqual(almacen[0].tipo, "cancelado")
            self.assertIn("lluvia", almacen[0].cuerpo)

    def test_09_walkover(self):
        with almacen_falso() as almacen:
            asyncio.run(service.notificar_partido(ctx_partido(), "match.walkover.confirmed", {}, {
                "dupla_no_presentada": "Dupla B", "dupla_beneficiada": "Dupla A"}))
            self.assertEqual(almacen[0].tipo, "walkover")
            self.assertIn("definido por W", almacen[0].cuerpo)
            self.assertIn("podría modificarse", almacen[0].cuerpo)

    def test_10_cambio_posterior_a_w(self):
        with almacen_falso() as almacen:
            asyncio.run(service.notificar_partido(ctx_partido(), "match.walkover.confirmed", {}))
            clave_w = almacen[0].evento_id
            asyncio.run(service.notificar_partido(
                ctx_partido(fecha_hora="2026-12-01T12:00:00+00:00", version="def456"),
                "match.updated", {"fecha_hora": {"antes": "10:00", "despues": "12:00"}}))
            self.assertNotEqual(clave_w, almacen[4].evento_id)
            self.assertEqual(almacen[4].tipo, "cambio_horario")

    def test_11_no_lee_ajenas(self):
        with almacen_falso() as almacen:
            asyncio.run(service.emitir("u1", "e1", "general", "Solo u1"))
            visibles_de_u2 = [n for n in almacen if n.user_id == "u2"]
            self.assertEqual(visibles_de_u2, [])

    def test_12_reintento_sin_duplicado(self):
        with almacen_falso() as almacen:
            args = ("u1", "evento-unico", "general", "Título", "Cuerpo")
            self.assertTrue(asyncio.run(service.emitir(*args)))
            self.assertFalse(asyncio.run(service.emitir(*args)))
            self.assertEqual(len(almacen), 1)

    def test_13_contrato_y_sse(self):
        with almacen_falso() as almacen:
            asyncio.run(service.emitir("u1", "e1", "proximo_partido", "Partido", "Cuerpo",
                                       partido_id="p1", metadata={"torneo": "T"}))
            salida = _out(almacen[0])
            for clave in ("id", "tipo", "titulo", "cuerpo", "partido_id", "leida", "creada_en"):
                self.assertIn(clave, salida)
            self.assertEqual(salida["metadata"], {"torneo": "T"})
            self.assertEqual(sum(1 for n in almacen if not n.leida), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
