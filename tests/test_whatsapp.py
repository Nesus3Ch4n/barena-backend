"""Pruebas sin DB de la normalizacion de telefonos para WhatsApp."""
import unittest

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


if __name__ == "__main__":
    unittest.main()

