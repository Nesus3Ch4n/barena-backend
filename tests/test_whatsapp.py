"""Pruebas sin DB de la normalizacion de telefonos para WhatsApp."""
import unittest

from app.whatsapp.service import telefono_e164


class WhatsappTest(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
