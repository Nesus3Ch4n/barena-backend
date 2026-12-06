"""Regresiones P0: migraciones, secretos y aislamiento por torneo."""
import ast
import asyncio
import importlib
import os
import subprocess
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("JWT_SECRET", "test-secret-32-chars-minimum")

# jose/passlib no están instalados en este entorno; se stubbean antes de importar app.
_jose = types.ModuleType("jose")
_jose.jwt = types.SimpleNamespace(encode=lambda *a, **k: "", decode=lambda *a, **k: {})
_jose.JWTError = Exception
sys.modules["jose"] = _jose
_passlib = types.ModuleType("passlib")
_passlib_context = types.ModuleType("passlib.context")


class _CryptContext:
    def __init__(self, *args, **kwargs):
        pass

    def hash(self, value):
        return value

    def verify(self, plain, hashed):
        return plain == hashed


_passlib_context.CryptContext = _CryptContext
_passlib.context = _passlib_context
sys.modules["passlib"] = _passlib
sys.modules["passlib.context"] = _passlib_context

from app.partidos import router as partidos_router  # noqa: E402
from app.partidos import service as partidos_service  # noqa: E402
from app.rankings import router as rankings_router  # noqa: E402
from app.shared import security  # noqa: E402
from app.shared.errors import AppError, BadRequest, Forbidden, NotFound  # noqa: E402
from app.torneos import router as torneos_router  # noqa: E402
from app.torneos import service as torneos_service  # noqa: E402


class FakeResult:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class FakeDB:
    def __init__(self, values):
        self.values = list(values)
        self.calls = 0
        self.flushes = 0

    async def execute(self, *args, **kwargs):
        value = self.values[self.calls] if self.calls < len(self.values) else None
        self.calls += 1
        if isinstance(value, Exception):
            raise value
        return FakeResult(value)

    async def flush(self):
        self.flushes += 1


def migration_graph():
    graph = {}
    for path in sorted((ROOT / "alembic" / "versions").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        facts = {}
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                name = node.targets[0]
                if isinstance(name, ast.Name) and name.id in {"revision", "down_revision"}:
                    try:
                        facts[name.id] = ast.literal_eval(node.value)
                    except ValueError:
                        pass
        if "revision" in facts:
            graph[facts["revision"]] = facts.get("down_revision")
    return graph


class MigrationTests(unittest.TestCase):
    def test_single_head(self):
        graph = migration_graph()
        children = set()
        for parents in graph.values():
            if isinstance(parents, str):
                children.add(parents)
            elif parents:
                children.update(parents)
        heads = set(graph) - children
        self.assertEqual(heads, {"021_merge_whatsapp_telegram"}, heads)

    def test_merge_and_table_creation(self):
        graph = migration_graph()
        self.assertEqual(set(graph["018_p0_fixes"]), {"008_bracket_enlaces", "017_observaciones"})
        self.assertEqual(graph["019_eventos_soft_delete"], "018_p0_fixes")
        self.assertEqual(graph["020_telegram_notificaciones"], "019_eventos_soft_delete")
        self.assertEqual(set(graph["021_merge_whatsapp_telegram"]), {"019_whatsapp_outbox", "020_telegram_notificaciones"})
        sql015 = (ROOT / "alembic" / "versions" / "015_oficiales_rol.py").read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS torneo_jueces", sql015)
        sql018 = (ROOT / "alembic" / "versions" / "018_p0_fixes.py").read_text(encoding="utf-8")
        for column in ("user_id", "cuerpo", "partido_id", "leida", "creada_en"):
            self.assertIn(column, sql018)
        sql019 = (ROOT / "alembic" / "versions" / "019_eventos_soft_delete_historial.py").read_text(encoding="utf-8")
        for columna in ("archivado_en", "archivado_por", "estado_anterior"):
            self.assertIn(columna, sql019)
        self.assertIn("clasificacion_historial", sql019)
        sql020 = (ROOT / "alembic" / "versions" / "020_telegram_notificaciones.py").read_text(encoding="utf-8")
        for tabla in ("telegram_integraciones", "telegram_notificaciones_pendientes", "telegram_config"):
            self.assertIn(tabla, sql020)
        for columna in ("token_vinculacion", "chat_id", "notificaciones_activas"):
            self.assertIn(columna, sql020)
        # sin cambios destructivos
        self.assertNotIn("DROP TABLE IF EXISTS torneos", sql019)
        self.assertNotIn("estado IN", sql019)


class SecretTests(unittest.TestCase):
    def _import_security(self, env):
        code = (
            "import sys,types;"
            "j=types.ModuleType('jose');j.jwt=types.SimpleNamespace(encode=lambda *a,**k:'',decode=lambda *a,**k:{});"
            "j.JWTError=Exception;sys.modules['jose']=j;"
            "p=types.ModuleType('passlib');c=types.ModuleType('passlib.context');"
            "c.CryptContext=type('C',(),{'__init__':lambda s,*a,**k:None});"
            "p.context=c;sys.modules['passlib']=p;sys.modules['passlib.context']=c;"
            "import app.shared.security"
        )
        child_env = os.environ.copy()
        child_env.pop("JWT_SECRET", None)
        child_env["ENVIRONMENT"] = env
        return subprocess.run(
            [sys.executable, "-c", code], cwd=ROOT, env=child_env, capture_output=True, text=True
        )

    def test_no_silent_dev_secret(self):
        for env in ("production", ""):
            result = self._import_security(env)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn("JWT_SECRET", result.stderr)

    def test_explicit_dev_env_allows_fallback(self):
        result = self._import_security("development")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_roles_come_from_db_not_token(self):
        request = SimpleNamespace(state=SimpleNamespace())
        creds = SimpleNamespace(credentials="token")
        with patch.object(security, "verify_token", return_value={"sub": "u1", "roles": ["organizador"]}), \
             patch("app.auth.service.get_roles_for_user", AsyncMock(return_value=["atleta"])):
            asyncio.run(security.get_current_user(request, creds, FakeDB([SimpleNamespace(id="u1")])))
        self.assertEqual(request.state.roles, ["atleta"])


class AuthorizationTests(unittest.TestCase):
    def test_organizer_role_does_not_grant_other_tournaments(self):
        db = FakeDB([
            SimpleNamespace(categoria_id="c1"),
            "t1",
            SimpleNamespace(id="t1", organizador_id="otro"),
        ])
        with self.assertRaises(Forbidden):
            asyncio.run(partidos_service.verify_juez_partido(db, "p1", "u1", ["organizador"]))

    def test_judge_db_error_fails_closed(self):
        db = FakeDB([
            SimpleNamespace(categoria_id="c1"),
            "t1",
            RuntimeError("relation torneo_jueces does not exist"),
        ])
        with self.assertRaises(AppError) as ctx:
            asyncio.run(partidos_service.verify_juez_partido(db, "p1", "u1", ["juez_anotador"]))
        self.assertEqual(ctx.exception.code, "MIGRACION_PENDIENTE")

    def test_categoria_owner_check_ignores_global_org_role(self):
        db = FakeDB([
            SimpleNamespace(rama_id="r1"),
            "t1",
            SimpleNamespace(id="t1", organizador_id="otro"),
        ])
        with self.assertRaises(Forbidden):
            asyncio.run(partidos_router._verify_categoria_owner(db, "c1", "u1", False, True))

    def test_pqr_helper_ignores_global_org_role(self):
        db = FakeDB([SimpleNamespace(id="t1", organizador_id="otro")])
        with self.assertRaises(AppError):
            asyncio.run(torneos_service._torneo_para_jueces(db, "t1", "u1", False, True))

    def test_private_rankings_not_visible_to_authenticated_user(self):
        db = FakeDB([SimpleNamespace(id="t1", publico=False, organizador_id="otro")])
        with self.assertRaises(NotFound):
            asyncio.run(rankings_router._exigir_posiciones(db, "t1", SimpleNamespace(id="u1"), ["atleta"]))

    def test_private_rankings_visible_to_owner(self):
        db = FakeDB([SimpleNamespace(id="t1", publico=False, organizador_id="u1")])
        asyncio.run(rankings_router._exigir_posiciones(db, "t1", SimpleNamespace(id="u1"), ["organizador"]))

    def test_public_live_checks_tournament_visibility(self):
        with patch.object(partidos_service, "_live_partido", AsyncMock(return_value=SimpleNamespace(categoria_id="c1"))), \
             patch("app.torneos.service.get_torneo_publico", AsyncMock(side_effect=NotFound("PRIVADO"))) as gate, \
             patch.object(partidos_service, "live_snapshot", AsyncMock(return_value={"ok": True})) as snap:
            with self.assertRaises(NotFound):
                asyncio.run(partidos_service.live_snapshot_public(FakeDB(["t1"]), "p1"))
        self.assertTrue(gate.called)
        self.assertFalse(snap.called)

    def test_live_read_requires_match_authorization(self):
        request = SimpleNamespace(state=SimpleNamespace(roles=["organizador"]))
        with patch.object(partidos_router, "verify_juez_partido", AsyncMock(side_effect=Forbidden("ajeno"))) as gate, \
             patch.object(partidos_router, "live_snapshot", AsyncMock()) as snap:
            with self.assertRaises(Forbidden):
                asyncio.run(partidos_router.live_get("p1", request, SimpleNamespace(id="u1"), FakeDB([])))
        self.assertTrue(gate.called)
        self.assertFalse(snap.called)

    def test_torneo_admin_helper_rejects_global_organizer(self):
        db = FakeDB([SimpleNamespace(id="t1", organizador_id="otro")])
        with self.assertRaises(Forbidden):
            asyncio.run(torneos_router._torneo_admin(db, "t1", "u1", False))

    def test_manual_partido_rejects_body_category_mismatch(self):
        db = FakeDB([
            SimpleNamespace(rama_id="r1"), "t1",
            SimpleNamespace(id="t1", organizador_id="u1"),
        ])
        request = SimpleNamespace(state=SimpleNamespace(roles=["organizador"]))
        with self.assertRaises(BadRequest):
            asyncio.run(partidos_router.crear_manual(
                "c1", SimpleNamespace(categoria_id="c2"), request, SimpleNamespace(id="u1"), db
            ))

    def test_grupo_mutations_scoped_to_categoria(self):
        with self.assertRaises(NotFound):
            asyncio.run(partidos_service.actualizar_grupo(FakeDB([None]), "c1", "g1", {"nombre": "A"}))
        with self.assertRaises(NotFound):
            asyncio.run(partidos_service.eliminar_grupo(FakeDB([None]), "c1", "g1"))


class SoftDeleteTests(unittest.TestCase):
    """FASE 3: DELETE archiva (no borra) y deja rastro en `auditoria`."""

    @staticmethod
    def _torneo(archivado=False):
        from datetime import datetime, timezone
        return SimpleNamespace(
            id="t1", nombre="Copa Barena", estado="activo",
            archivado_en=datetime(2026, 1, 1, tzinfo=timezone.utc) if archivado else None,
            archivado_por=None, estado_anterior=None,
        )

    def test_delete_torneo_archiva_y_audita(self):
        torneo = self._torneo()
        db = FakeDB([torneo, None])  # select + INSERT en auditoria
        out = asyncio.run(torneos_service.delete_torneo(db, "t1", "u1"))
        self.assertIsNotNone(torneo.archivado_en)
        self.assertEqual(torneo.estado, "activo")  # el CHECK de estado no cambia
        self.assertEqual(torneo.estado_anterior, "activo")
        self.assertEqual(torneo.archivado_por, "u1")
        self.assertEqual(db.calls, 2)  # la 2ª llamada es la auditoría
        self.assertFalse(hasattr(db, "delete"))  # sin borrado físico

    def test_delete_torneo_ya_archivado_es_idempotente(self):
        torneo = self._torneo(archivado=True)
        db = FakeDB([torneo])
        asyncio.run(torneos_service.delete_torneo(db, "t1", "u1"))
        self.assertEqual(db.calls, 1)  # no vuelve a auditar

    def test_restaurar_torneo_limpia_el_archivo(self):
        torneo = self._torneo(archivado=True)
        torneo.estado_anterior = "activo"
        db = FakeDB([torneo, None])
        out = asyncio.run(torneos_service.restaurar_torneo(db, "t1", "u1"))
        self.assertIsNone(torneo.archivado_en)
        self.assertIsNone(torneo.archivado_por)
        self.assertIsNone(torneo.estado_anterior)
        self.assertEqual(db.calls, 2)

    def test_delete_torneo_inexistente_no_audita(self):
        db = FakeDB([None])
        with self.assertRaises(NotFound):
            asyncio.run(torneos_service.delete_torneo(db, "no-existe", "u1"))
        self.assertEqual(db.calls, 1)

    def test_endpoint_delete_sigue_existente(self):
        rutas = {r.path: r.methods for r in torneos_router.router.routes}
        self.assertIn("/torneos/{torneo_id}", rutas)
        self.assertIn("DELETE", rutas["/torneos/{torneo_id}"])
        self.assertIn("/torneos/{torneo_id}/restaurar", rutas)
        self.assertIn("POST", rutas["/torneos/{torneo_id}/restaurar"])


if __name__ == "__main__":
    unittest.main()
