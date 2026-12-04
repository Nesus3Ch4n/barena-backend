"""Pruebas sin DB del motor determinista de predicciones."""
import unittest
from types import SimpleNamespace

from app.predicciones.service import (
    _clasificados,
    _ganador,
    _prediccion,
    _prob_elo,
    _elo,
)


def partido(local, visit, ganador=None, pid="p1", finalizado=None):
    return SimpleNamespace(
        id=pid,
        equipo_local_id=local,
        equipo_visit_id=visit,
        ganador_id=ganador,
        walkover_equipo_id=None,
        finalizado_en=finalizado,
        fecha_hora=None,
    )


def set_ganado(equipo_id):
    return SimpleNamespace(ganador_id=equipo_id, pts_local=21, pts_visitante=15)


class PrediccionesTest(unittest.TestCase):
    def test_probabilidad_elo_simetrica(self):
        self.assertAlmostEqual(_prob_elo(1500, 1500), 0.5)
        self.assertAlmostEqual(_prob_elo(1600, 1400) + _prob_elo(1400, 1600), 1.0)

    def test_elo_sube_al_ganador(self):
        ratings = _elo([partido("a", "b", ganador="a")], {})
        self.assertGreater(ratings["a"], 1500)
        self.assertLess(ratings["b"], 1500)
        self.assertAlmostEqual(ratings["a"] + ratings["b"], 3000)

    def test_margen_de_sets_pesa_mas(self):
        seco = _elo([partido("a", "b", ganador="a")], {
            "p1": [set_ganado("a"), set_ganado("a")],
        })
        ajustado = _elo([partido("a", "b", ganador="a")], {
            "p1": [set_ganado("a"), set_ganado("b"), set_ganado("a")],
        })
        self.assertGreater(seco["a"], ajustado["a"])

    def test_ganador_desde_sets_si_falta_campo(self):
        p = partido("a", "b")
        sets = [set_ganado("a"), set_ganado("a")]
        self.assertEqual(_ganador(p, sets), "a")

    def test_prediccion_suma_uno_y_marca_favorito(self):
        equipos = {"a": SimpleNamespace(nombre="A"), "b": SimpleNamespace(nombre="B")}
        data = _prediccion(partido("a", "b"), equipos, {"a": 1600, "b": 1400}, [], {})
        self.assertAlmostEqual(data["prob_local"] + data["prob_visitante"], 1.0)
        self.assertEqual(data["favorito_id"], "a")
        self.assertIn(data["confianza"], ("baja", "media", "alta"))

    def test_prediccion_sin_equipos_definidos(self):
        equipos = {"b": SimpleNamespace(nombre="B")}
        data = _prediccion(partido("a", "b"), equipos, {}, [], {})
        self.assertIsNone(data)

    def test_clasificados_directos_mas_repechaje(self):
        categoria = SimpleNamespace(avance_x_grupo=2, clasificados=16)
        grupo_rows, general = [], []
        n = 0
        for g in range(6):
            for pos in range(1, 5):
                n += 1
                fila = {
                    "equipo_id": f"e{n}", "equipo_nombre": f"E{n}",
                    "grupo_id": f"g{g}", "grupo_nombre": f"G{g}", "posicion": pos,
                }
                grupo_rows.append(fila)
                general.append({"equipo_id": f"e{n}", "equipo_nombre": f"E{n}", "posicion": n})
        clasificados = _clasificados(categoria, grupo_rows, general)
        self.assertEqual(len(clasificados), 16)
        self.assertEqual(sum(1 for c in clasificados if c["via"] == "directo"), 12)
        self.assertEqual(sum(1 for c in clasificados if c["via"] == "repechaje"), 4)

    def test_clasificados_recorta_si_el_cupo_es_menor(self):
        categoria = SimpleNamespace(avance_x_grupo=2, clasificados=8)
        grupo_rows, general = [], []
        n = 0
        for g in range(6):
            for pos in range(1, 5):
                n += 1
                grupo_rows.append({
                    "equipo_id": f"e{n}", "equipo_nombre": f"E{n}",
                    "grupo_id": f"g{g}", "grupo_nombre": f"G{g}", "posicion": pos,
                })
                general.append({"equipo_id": f"e{n}", "equipo_nombre": f"E{n}", "posicion": n})
        clasificados = _clasificados(categoria, grupo_rows, general)
        self.assertEqual(len(clasificados), 8)
        self.assertTrue(all(c["via"] == "directo" for c in clasificados))


class ChatTest(unittest.IsolatedAsyncioTestCase):
    def test_serializar_recorta_si_el_contexto_es_grande(self):
        from app.predicciones import chat
        contexto = {
            "categorias": [{
                "tabla_general": [{"equipo_nombre": "X" * 200}] * 50,
                "tabla_grupos": [{"equipo_nombre": "Y" * 200}] * 50,
                "proximos_partidos": [{"local": "Z" * 200}] * 50,
            }],
            "resultados_recientes": [{"local": "W" * 200}] * 50,
        }
        texto = chat._serializar(contexto, max_chars=500)
        self.assertLessEqual(len(texto), 520)
        self.assertIn("truncado", texto)

    def test_contexto_no_expone_user_id(self):
        from app.predicciones import chat
        compacto = chat._compactar({
            "torneo": {"nombre": "T"},
            "contexto_usuario": {"user_id": "secreto", "equipos": [{"nombre": "Dupla"}]},
            "categorias": [],
        }, [])
        self.assertNotIn("secreto", str(compacto))
        self.assertEqual(compacto["tu_participacion"]["equipos"], ["Dupla"])

    async def test_responder_sin_api_key_falla_503(self):
        from unittest.mock import patch
        from app.predicciones import chat
        from app.shared.errors import AppError
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(AppError) as ctx:
                await chat.responder("¿Quién gana?", "{}")
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(ctx.exception.code, "CHAT_NO_CONFIGURADO")


if __name__ == "__main__":
    unittest.main()
