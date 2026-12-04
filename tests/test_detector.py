import io
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import motion_recorder as mr  # noqa: E402

N = mr.PIXELES


def plano(valor=100):
    return bytes([valor]) * N


def con_bloque(base, x, y, w, h, valor):
    """Frame con un rectángulo de otro nivel de gris (un 'objeto')."""
    f = bytearray(base)
    for fila in range(y, y + h):
        for col in range(x, x + w):
            f[fila * mr.ANCHO + col] = valor
    return bytes(f)


def correr(det, frames, fps=5):
    """Procesa frames y devuelve la lista de (tipo, t) y los estados."""
    eventos, estados = [], []
    for i, fr in enumerate(frames):
        _, estado, ev = det.procesar(fr, i / fps)
        eventos += ev
        estados.append(estado)
    return eventos, estados


class NivelTest(unittest.TestCase):
    def test_estatico_es_cero(self):
        self.assertEqual(mr.nivel_movimiento(plano(), plano()), 0)

    def test_cambio_brusco_localizado(self):
        # bloque de 20x20 = 400 px de 14400 -> 27 ‰
        a, b = plano(), con_bloque(plano(), 10, 10, 20, 20, 200)
        self.assertEqual(mr.nivel_movimiento(a, b), 1000 * 400 // N)

    def test_cambio_global_de_brillo_se_compensa(self):
        self.assertEqual(mr.nivel_movimiento(plano(100), plano(160)), 0)

    def test_cambio_de_luz_parcial_no_cuenta_como_movimiento(self):
        # la mitad de la imagen se ilumina: nivel > MAX_CAMBIO_LUZ
        b = con_bloque(plano(), 0, 0, mr.ANCHO, mr.ALTO // 2 + 10, 220)
        det = mr.DetectorMovimiento(8)
        _, estados = correr(det, [plano(), b, plano(), b, plano(), b])
        self.assertNotIn("activo", estados)

    def test_cambio_suave_como_sombra_no_dispara(self):
        # cambio de 10 niveles (< DIF_PIXEL) en gran parte de la imagen
        b = con_bloque(plano(), 0, 0, mr.ANCHO, 60, 110)
        self.assertEqual(mr.nivel_movimiento(plano(), b), 0)


class EventosTest(unittest.TestCase):
    def secuencia_movimiento(self, n):
        base = plano()
        return [con_bloque(base, 5 + 6 * (i % 2), 10, 20, 20, 220) for i in range(n)]

    def test_quieto_no_genera_eventos(self):
        det = mr.DetectorMovimiento(8)
        eventos, _ = correr(det, [plano()] * 50)
        self.assertEqual(eventos, [])

    def test_un_destello_aislado_no_dispara(self):
        det = mr.DetectorMovimiento(8, confirmar=3)
        frames = [plano()] * 5 + [con_bloque(plano(), 0, 0, 30, 30, 250)] + [plano()] * 40
        eventos, _ = correr(det, frames)
        self.assertEqual(eventos, [])

    def test_parpadeo_de_luz_no_dispara(self):
        det = mr.DetectorMovimiento(8)
        frames = [plano(100 if i % 2 else 180) for i in range(60)]
        eventos, _ = correr(det, frames)
        self.assertEqual(eventos, [])

    def test_movimiento_sostenido_abre_y_cierra(self):
        det = mr.DetectorMovimiento(8, confirmar=3, fin_segundos=5)
        frames = [plano()] * 5 + self.secuencia_movimiento(20) + [plano()] * 40
        eventos, _ = correr(det, frames)
        self.assertEqual([e[0] for e in eventos], ["inicio", "fin"])
        (_, t_ini), (_, t_fin) = eventos
        # el inicio se fecha en el primer frame con movimiento (frame 5 -> t=1.0)
        self.assertAlmostEqual(t_ini, 1.0)
        # el último frame activo es el 25: la desaparición del objeto también cambia
        self.assertAlmostEqual(t_fin, 25 / 5)

    def test_pausa_corta_no_parte_el_evento(self):
        det = mr.DetectorMovimiento(8, confirmar=3, fin_segundos=5)
        mov = self.secuencia_movimiento(10)
        frames = [plano()] + mov + [plano()] * 10 + mov + [plano()] * 40
        eventos, _ = correr(det, frames)
        self.assertEqual([e[0] for e in eventos], ["inicio", "fin"])

    def test_pausa_larga_separa_dos_eventos(self):
        det = mr.DetectorMovimiento(8, confirmar=3, fin_segundos=5)
        mov = self.secuencia_movimiento(10)
        frames = [plano()] + mov + [plano()] * 60 + mov + [plano()] * 40
        eventos, _ = correr(det, frames)
        self.assertEqual([e[0] for e in eventos], ["inicio", "fin", "inicio", "fin"])

    def test_umbral_mas_alto_ignora_movimientos_pequenos(self):
        pequeno = [con_bloque(plano(), 5 + 6 * (i % 2), 10, 12, 12, 220) for i in range(20)]  # ~10 ‰
        bajo, _ = correr(mr.DetectorMovimiento(8), [plano()] + pequeno + [plano()] * 40)
        alto, _ = correr(mr.DetectorMovimiento(50), [plano()] + pequeno + [plano()] * 40)
        self.assertTrue(bajo)
        self.assertEqual(alto, [])

    def test_frame_de_tamano_incorrecto(self):
        with self.assertRaises(ValueError):
            mr.DetectorMovimiento(8).procesar(b"xx", 0)


class LecturaTest(unittest.TestCase):
    def test_leer_frames_descarta_el_incompleto(self):
        flujo = io.BytesIO(plano(1) + plano(2) + b"parcial")
        frames = list(mr.leer_frames(flujo))
        self.assertEqual([f[0] for f in frames], [1, 2])


class ConfigDetectorTest(unittest.TestCase):
    def test_valores_por_defecto_y_validacion(self):
        base = 'CAM_USER="u"\nCAM_PASS="p"\nCAMERAS=("S|1.1.1.1")\n'
        cfg = mr.validar_config(mr.parsear_config(base))
        self.assertEqual((cfg["MOTION_THRESHOLD"], cfg["MOTION_CONFIRM"],
                          cfg["MOTION_END_SECONDS"]), (8, 3, 5))
        with self.assertRaisesRegex(mr.ConfigError, "MOTION_THRESHOLD"):
            mr.validar_config(mr.parsear_config(base + "MOTION_THRESHOLD=0\n"))

    def test_comando_detector(self):
        cmd = mr.comando_detector({}, "/run/e.ffconcat")
        self.assertEqual(cmd[cmd.index("-i") + 1], "/run/e.ffconcat")
        self.assertIn("-an", cmd)
        vf = cmd[cmd.index("-vf") + 1]
        self.assertIn("fps=5", vf)
        self.assertIn("scale=160:90", vf)
        self.assertIn("format=gray", vf)
        self.assertEqual(cmd[-1], "-")


if __name__ == "__main__":
    unittest.main()


class LogDeEventosTest(unittest.TestCase):
    def test_el_fin_informa_el_nivel_maximo(self):
        import io as _io
        from contextlib import redirect_stderr
        cfg = {"CAM_PASS": "p", "CAM_USER": "u", "CAM_PORT": 554, "STREAM_DETECT": "s2",
               "MOTION_THRESHOLD": 8, "MOTION_CONFIRM": 3, "MOTION_END_SECONDS": 5}
        reloj = iter(i / 5 for i in range(1000))
        v = mr.VigiladorMovimiento("Sala", "1.1.1.1", cfg, None, reloj=lambda: next(reloj))
        base = plano()
        mov = [con_bloque(base, 5 + 6 * (i % 2), 10, 20, 20, 220) for i in range(10)]
        grande = [con_bloque(base, 5 + 6 * (i % 2), 10, 60, 40, 220) for i in range(3)]
        frames = [plano()] + mov + grande + mov + [plano()] * 40
        proc = type("P", (), {"stdout": _io.BytesIO(b"".join(frames))})()
        err = _io.StringIO()
        with redirect_stderr(err):
            v._leer(proc)
        lineas = [l for l in err.getvalue().splitlines() if "movimiento" in l]
        self.assertEqual(len(lineas), 2)
        self.assertIn("INICIO", lineas[0])
        self.assertIn("FIN", lineas[1])
        nivel_grande = max(mr.nivel_movimiento(a, b) for a, b in zip(frames, frames[1:]))
        self.assertIn(f"nivel máximo {nivel_grande}‰", lineas[1])
        self.assertIn("umbral 8‰", lineas[1])


class NegroTest(unittest.TestCase):
    def test_brillo_medio(self):
        self.assertEqual(mr.brillo_medio(plano(0)), 0)
        self.assertEqual(mr.brillo_medio(plano(114)), 114)

    def test_avisa_una_vez_tras_el_plazo_y_al_volver(self):
        d = mr.DetectorNegro(60)
        self.assertIsNone(d.procesar(0, 0))
        self.assertIsNone(d.procesar(0, 59))
        self.assertEqual(d.procesar(0, 60), "negro")
        self.assertIsNone(d.procesar(0, 600))          # sin repetir
        self.assertEqual(d.procesar(120, 601), "restablecido")
        self.assertIsNone(d.procesar(120, 602))

    def test_negro_breve_no_avisa(self):
        d = mr.DetectorNegro(60)
        for t in range(0, 50):
            self.assertIsNone(d.procesar(0, t))
        self.assertIsNone(d.procesar(80, 50))          # vuelve antes del plazo
        self.assertIsNone(d.procesar(0, 51))
        self.assertIsNone(d.procesar(0, 110))          # el plazo se reinició
        self.assertEqual(d.procesar(0, 111), "negro")

    def test_escena_oscura_no_es_negro(self):
        d = mr.DetectorNegro(1)
        self.assertIsNone(d.procesar(mr.BRILLO_NEGRO + 1, 0))
        self.assertIsNone(d.procesar(mr.BRILLO_NEGRO + 1, 100))

    def test_el_vigilador_avisa_con_frames_negros(self):
        import io as _io
        from contextlib import redirect_stderr
        cfg = {"CAM_PASS": "p", "CAM_USER": "u", "CAM_PORT": 554, "STREAM_DETECT": "s2",
               "MOTION_THRESHOLD": 8, "MOTION_CONFIRM": 3, "MOTION_END_SECONDS": 5,
               "BLACK_ALERT_MINUTES": 1}
        reloj = iter(i / 5 for i in range(10000))
        v = mr.VigiladorMovimiento("Sanaderm", "1.1.1.1", cfg, None, reloj=lambda: next(reloj))
        frames = [plano(0)] * (5 * 70) + [plano(100)] * 5      # 70 s negro y vuelve
        proc = type("P", (), {"stdout": _io.BytesIO(b"".join(frames))})()
        from unittest import mock
        with mock.patch.object(mr, "avisar") as aviso, redirect_stderr(_io.StringIO()):
            v._leer(proc)
        textos = [c[0][0] for c in aviso.call_args_list]
        self.assertEqual(len(textos), 2)
        self.assertIn("1 min en negro", textos[0])
        self.assertIn("volvió", textos[1])

    def test_desactivado_con_cero(self):
        cfg = {"CAM_PASS": "p", "CAM_USER": "u", "CAM_PORT": 554, "STREAM_DETECT": "s2",
               "MOTION_THRESHOLD": 8, "MOTION_CONFIRM": 3, "MOTION_END_SECONDS": 5,
               "BLACK_ALERT_MINUTES": 0}
        self.assertIsNone(mr.VigiladorMovimiento("S", "1.1.1.1", cfg, None).negro)
