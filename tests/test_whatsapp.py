"""Pruebas sin DB de la normalizacion de telefonos para WhatsApp."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.shared.errors import AppError
from app.whatsapp import service
from app.whatsapp.service import telefono_e164


class _Resultado:
    def __init__(self, valor=None, rowcount=0):
        self._valor = valor
        self.rowcount = rowcount

    def scalar_one_or_none(self):
        return self._valor


class _Sesion:
    def __init__(self, telefono, rowcount=1):
        self.telefono = telefono
        self.rowcount = rowcount
        self.llamadas = 0

    async def execute(self, _stmt):
        self.llamadas += 1
        return _Resultado(self.telefono) if self.llamadas == 1 else _Resultado(rowcount=self.rowcount)

    async def commit(self):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


class _Fabrica:
    def __init__(self, sesion):
        self.sesion = sesion

    def __call__(self):
        return self.sesion


class WhatsappTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.original = service._session_factory

    async def asyncTearDown(self):
        service._session_factory = self.original

    def test_celular_colombiano_de_diez_digitos(self):
        self.assertEqual(telefono_e164("300 123 4567"), "+573001234567")

    def test_ya_tiene_indicativo(self):
        self.assertEqual(telefono_e164("+57 300-123-4567"), "+573001234567")

    def test_prefijo_internacional_00(self):
        self.assertEqual(telefono_e164("0057 3001234567"), "+573001234567")

    def test_vacios_y_basura(self):
        for valor in (None, "", "   ", "abc", "123"):
            self.assertIsNone(telefono_e164(valor))

    def test_demasiado_largo(self):
        self.assertIsNone(telefono_e164("1234567890123456"))

    async def test_encola_solo_con_telefono_valido(self):
        service._session_factory = _Fabrica(_Sesion("3001234567"))
        self.assertTrue(await service.encolar("u1", "evt1", "general", "Hola"))
        service._session_factory = _Fabrica(_Sesion(None))
        self.assertFalse(await service.encolar("u1", "evt1", "general", "Hola"))
        service._session_factory = _Fabrica(_Sesion("abc"))
        self.assertFalse(await service.encolar("u1", "evt1", "general", "Hola"))

    async def test_encola_ignora_duplicado(self):
        service._session_factory = _Fabrica(_Sesion("3001234567", rowcount=0))
        self.assertFalse(await service.encolar("u1", "evt1", "general", "Hola"))


class _ResultadoProceso:
    def __init__(self, escalar=None, filas=None):
        self._escalar = escalar
        self._filas = filas or []

    def scalar(self):
        return self._escalar

    def scalars(self):
        return self

    def all(self):
        return self._filas


class _SesionProceso:
    def __init__(self, filas, libre=True):
        self.filas = filas
        self.libre = libre
        self.llamadas = 0
        self.commits = 0
        self.rollbacks = 0

    async def execute(self, _stmt):
        self.llamadas += 1
        if self.llamadas == 1:
            return _ResultadoProceso(escalar=self.libre)
        if self.llamadas == 2 and self.libre:
            return _ResultadoProceso(filas=self.filas)
        return _ResultadoProceso(escalar=True)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


def _fila():
    return SimpleNamespace(
        id="f1", titulo="Hola", cuerpo=None, telefono="+573001234567",
        estado="borrador", intentos=0, proveedor=None, ultimo_error=None,
        enviado_en=None, creado_en=None,
    )


class WhatsappProcesoTest(unittest.IsolatedAsyncioTestCase):
    def test_configurado_requiere_las_tres_variables(self):
        from app.whatsapp import evolution
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(evolution.configurado())
        with patch.dict(os.environ, {
            "EVOLUTION_API_URL": "http://localhost:8080",
            "EVOLUTION_API_KEY": "k",
            "EVOLUTION_INSTANCE": "barena",
        }, clear=True):
            self.assertTrue(evolution.configurado())

    async def test_procesar_sin_gateway_falla_503(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(AppError) as ctx:
                await service.procesar()
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(ctx.exception.code, "WHATSAPP_NO_CONFIGURADO")

    async def test_procesar_envia_y_marca_enviado(self):
        fila = _fila()
        enviados = []

        async def enviar(telefono, texto):
            enviados.append((telefono, texto))

        resultado = await service.procesar(
            session_factory=_Fabrica(_SesionProceso([fila])), enviar=enviar
        )
        self.assertEqual(resultado["enviados"], 1)
        self.assertEqual(fila.estado, "enviado")
        self.assertEqual(fila.intentos, 1)
        self.assertEqual(fila.proveedor, "evolution")
        self.assertIsNone(fila.ultimo_error)
        self.assertEqual(enviados, [("+573001234567", "Hola")])

    async def test_procesar_marca_error_sin_romper_el_lote(self):
        fila = _fila()

        async def enviar(_telefono, _texto):
            raise RuntimeError("boom")

        resultado = await service.procesar(
            session_factory=_Fabrica(_SesionProceso([fila])), enviar=enviar
        )
        self.assertEqual(resultado["errores"], 1)
        self.assertEqual(fila.estado, "error")
        self.assertEqual(fila.intentos, 1)
        self.assertEqual(fila.ultimo_error, "boom")

    async def test_procesar_no_hace_nada_si_otro_proceso_tiene_el_lock(self):
        sesion = _SesionProceso([], libre=False)
        resultado = await service.procesar(
            session_factory=_Fabrica(sesion), enviar=lambda *_: None
        )
        self.assertTrue(resultado["ocupado"])
        self.assertEqual(resultado["procesados"], 0)

    async def test_evolution_envia_numero_sin_mas_y_apikey(self):
        from app.whatsapp import evolution

        class Cliente:
            def __init__(self):
                self.kw = None

            async def post(self, url, headers=None, json=None):
                self.kw = (url, headers, json)
                return SimpleNamespace(status_code=200, text="ok")

        cliente = Cliente()
        with patch.dict(os.environ, {
            "EVOLUTION_API_URL": "http://gateway:8080/",
            "EVOLUTION_API_KEY": "k",
            "EVOLUTION_INSTANCE": "barena",
        }, clear=True):
            await evolution.enviar_texto("+573001234567", "Hola", cliente=cliente)

        self.assertEqual(cliente.kw[0], "http://gateway:8080/message/sendText/barena")
        self.assertEqual(cliente.kw[1], {"apikey": "k"})
        self.assertEqual(cliente.kw[2], {"number": "573001234567", "text": "Hola"})

    async def test_evolution_reporta_error_http(self):
        from app.whatsapp import evolution

        class Cliente:
            async def post(self, *_args, **_kwargs):
                return SimpleNamespace(status_code=500, text="boom")

        with patch.dict(os.environ, {
            "EVOLUTION_API_URL": "http://gateway:8080",
            "EVOLUTION_API_KEY": "k",
            "EVOLUTION_INSTANCE": "barena",
        }, clear=True):
            with self.assertRaises(evolution.EvolutionError) as ctx:
                await evolution.enviar_texto("+573001234567", "Hola", cliente=Cliente())
        self.assertIn("500", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()

