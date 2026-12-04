import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import motion_recorder as mr  # noqa: E402
from test_detector import con_bloque, plano  # noqa: E402

BASE = 'CAM_USER="u"\nCAM_PASS="p"\nCAMERAS=("Sala|1.1.1.1" "Entrada|1.1.1.2")\n'


def cfg(extra=""):
    return mr.validar_config(mr.parsear_config(BASE + extra))


class ConfigZonasTest(unittest.TestCase):
    def test_por_defecto_vacios(self):
        c = cfg()
        self.assertEqual((c["UMBRALES"], c["MASCARAS"]), ({}, {}))

    def test_umbral_por_camara(self):
        c = cfg('MOTION_THRESHOLDS=("Entrada|25")\n')
        self.assertEqual(c["UMBRALES"], {"Entrada": 25})

    def test_zonas_varias_por_camara(self):
        c = cfg('MOTION_MASKS=("Sala|0,0,50,20" "Sala|80,80,20,20" "Entrada|10,10,5,5")\n')
        self.assertEqual(c["MASCARAS"]["Sala"], [(0, 0, 50, 20), (80, 80, 20, 20)])
        self.assertEqual(len(c["MASCARAS"]["Entrada"]), 1)

    def test_errores(self):
        for extra, texto in (
                ('MOTION_THRESHOLDS=("Cocina|10")\n', "no está en CAMERAS"),
                ('MOTION_THRESHOLDS=("Sala|0")\n', "entre 1 y 1000"),
                ('MOTION_THRESHOLDS=("Sala|x")\n', "entero"),
                ('MOTION_THRESHOLDS=("Sala|5" "Sala|6")\n', "repetida"),
                ('MOTION_MASKS=("Sala|0,0,50")\n', "x,y,ancho,alto"),
                ('MOTION_MASKS=("Sala|60,0,50,10")\n', "se sale"),
                ('MOTION_MASKS=("Sala|0,0,100,100")\n', "toda la imagen"),
                ('MOTION_MASKS=("Sala")\n', "inválido")):
            with self.assertRaisesRegex(mr.ConfigError, texto, msg=extra):
                cfg(extra)


class MascaraTest(unittest.TestCase):
    def test_sin_zonas_analiza_todo(self):
        self.assertIsNone(mr.indices_analizados([]))

    def test_mitad_izquierda_ignorada(self):
        idx = mr.indices_analizados([(0, 0, 50, 100)])
        self.assertEqual(len(idx), mr.PIXELES // 2)
        self.assertTrue(all(i % mr.ANCHO >= mr.ANCHO // 2 for i in idx))

    def test_movimiento_en_zona_ignorada_no_cuenta(self):
        idx = mr.indices_analizados([(0, 0, 50, 100)])
        izq = con_bloque(plano(), 10, 10, 30, 30, 220)      # columnas 10-39: izquierda
        der = con_bloque(plano(), 100, 10, 30, 30, 220)     # columnas 100-129: derecha
        self.assertEqual(mr.nivel_movimiento(plano(), izq, idx), 0)
        self.assertGreater(mr.nivel_movimiento(plano(), der, idx), 0)
        # el nivel se mide sobre el área analizada (la mitad)
        self.assertEqual(mr.nivel_movimiento(plano(), der, idx), 1000 * 900 // len(idx))

    def test_detector_con_zonas_ignora_la_persiana(self):
        persiana = [con_bloque(plano(), 5 + 6 * (i % 2), 10, 20, 20, 220) for i in range(20)]
        sin, con = mr.DetectorMovimiento(8), mr.DetectorMovimiento(8, zonas=[(0, 0, 30, 60)])
        eventos = {}
        for nombre, det in (("sin", sin), ("con", con)):
            ev = []
            for i, fr in enumerate([plano()] + persiana + [plano()] * 40):
                ev += det.procesar(fr, i / 5)[2]
            eventos[nombre] = ev
        self.assertTrue(eventos["sin"])
        self.assertEqual(eventos["con"], [])

    def test_vigilador_usa_umbral_y_zonas_de_su_camara(self):
        c = cfg('MOTION_THRESHOLDS=("Entrada|25")\nMOTION_MASKS=("Entrada|0,0,10,10")\n')
        e = mr.VigiladorMovimiento("Entrada", "1.1.1.2", c, None)
        s = mr.VigiladorMovimiento("Sala", "1.1.1.1", c, None)
        self.assertEqual((e.detector.umbral, s.detector.umbral), (25, 8))
        self.assertIsNotNone(e.detector.indices)
        self.assertIsNone(s.detector.indices)


class EstadoTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.d, True))

    def test_escribir_y_leer(self):
        mr.escribir_estado_camara("Sala", {"t": 1, "niveles": [0, 5]}, self.d)
        self.assertEqual(mr.leer_estado_camara("Sala", self.d)["niveles"], [0, 5])
        self.assertIsNone(mr.leer_estado_camara("Otra", self.d))

    def test_el_vigilador_exporta_cada_segundo(self):
        import io as _io
        from unittest import mock
        c = cfg()
        reloj = iter(i / 5 for i in range(1000))
        v = mr.VigiladorMovimiento("Sala", "1.1.1.1", c, None, reloj=lambda: next(reloj))
        v.exportar_estado = True
        frames = [plano()] * 12
        proc = type("P", (), {"stdout": _io.BytesIO(b"".join(frames))})()
        with mock.patch.object(mr, "carpeta_estado", return_value=self.d):
            v._leer(proc)
        e = mr.leer_estado_camara("Sala", self.d)
        self.assertEqual(e["umbral"], 8)
        self.assertEqual(e["brillo"], 100)
        self.assertFalse(e["en_evento"])
        self.assertTrue(1 <= len(e["niveles"]) <= 6)


if __name__ == "__main__":
    unittest.main()


class RafagaTest(unittest.TestCase):
    def test_descarta_frames_que_llegan_demasiado_rapido(self):
        import io as _io
        c = cfg()
        # 100 frames en 1 s de reloj (ráfaga), luego 10 frames normales a 5 fps
        tiempos = [i / 100 for i in range(100)] + [1 + i / 5 for i in range(10)]
        reloj = iter(tiempos)
        v = mr.VigiladorMovimiento("Sala", "1.1.1.1", c, None, reloj=lambda: next(reloj))
        proc = type("P", (), {"stdout": _io.BytesIO(plano() * len(tiempos))})()
        v._leer(proc)
        self.assertEqual(v.descartados, 100 - mr.MAX_FRAMES_POR_SEGUNDO)

    def test_no_descarta_frames_normales_que_llegan_juntos(self):
        import io as _io
        c = cfg()
        # 5 fps, pero llegan de dos en dos (variación normal de la tubería)
        tiempos = sorted([s + d for s in range(10) for d in (0.0, 0.01, 0.4, 0.41, 0.8)])
        reloj = iter(tiempos)
        v = mr.VigiladorMovimiento("Sala", "1.1.1.1", c, None, reloj=lambda: next(reloj))
        proc = type("P", (), {"stdout": _io.BytesIO(plano() * len(tiempos))})()
        v._leer(proc)
        self.assertEqual(v.descartados, 0)

    def test_el_comando_del_detector_usa_reloj_local(self):
        cmd = mr.comando_detector({}, "/x.ffconcat")
        self.assertLess(cmd.index("-use_wallclock_as_timestamps"), cmd.index("-i"))
