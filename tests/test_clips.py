import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import motion_recorder as mr  # noqa: E402

HAY_FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")


def plan(pre=10, post=15, maximo=120, margen=20):
    return mr.PlanificadorClips(pre, post, maximo, margen)


class PlanificadorTest(unittest.TestCase):
    def test_evento_simple_espera_post_roll_y_margen(self):
        p = plan()
        p.evento("inicio", 100)
        p.evento("fin", 110)
        self.assertEqual(p.listos(144), [])
        self.assertEqual(p.listos(145), [(90, 125)])
        self.assertEqual(p.listos(500), [])  # no se entrega dos veces

    def test_evento_en_curso_no_se_entrega(self):
        p = plan()
        p.evento("inicio", 100)
        self.assertEqual(p.listos(110), [])

    def test_eventos_seguidos_se_fusionan(self):
        p = plan()
        p.evento("inicio", 100)
        p.evento("fin", 110)
        p.evento("inicio", 120)   # su pre-roll (110) cae dentro del post-roll
        p.evento("fin", 130)
        self.assertEqual(p.listos(300), [(90, 145)])

    def test_eventos_lejanos_son_clips_distintos(self):
        p = plan()
        p.evento("inicio", 100)
        p.evento("fin", 110)
        p.evento("inicio", 200)
        p.evento("fin", 205)
        self.assertEqual(p.listos(1000), [(90, 125), (190, 220)])

    def test_limite_de_la_fusion(self):
        # justo en el borde: pre-roll del nuevo (125) == fin del post-roll (125)
        p = plan()
        p.evento("inicio", 100)
        p.evento("fin", 110)
        p.evento("inicio", 135)
        p.evento("fin", 140)
        self.assertEqual(p.listos(1000), [(90, 155)])

    def test_duracion_maxima_en_evento_largo(self):
        p = plan()
        p.evento("inicio", 100)
        self.assertEqual(p.listos(229), [])
        self.assertEqual(p.listos(230), [(90, 210)])
        p.evento("fin", 250)
        self.assertEqual(p.listos(1000), [(210, 265)])

    def test_clip_cerrado_mas_largo_que_el_maximo_se_trocea(self):
        p = plan(maximo=50)
        p.evento("inicio", 100)
        p.evento("fin", 180)
        piezas = p.listos(1000)
        self.assertEqual(piezas, [(90, 140), (140, 190), (190, 195)])
        for d, h in piezas:
            self.assertLessEqual(h - d, 50)

    def test_eventos_inconsistentes_se_ignoran(self):
        p = plan()
        p.evento("fin", 50)
        p.evento("inicio", 100)
        p.evento("inicio", 105)
        p.evento("fin", 110)
        self.assertEqual(p.listos(1000), [(90, 125)])


class RecorteTest(unittest.TestCase):
    def test_inicio_con_margen_y_duracion(self):
        self.assertEqual(mr.recorte(100, 115, 140), (14.0, 26.0))

    def test_ventana_antes_del_buffer(self):
        # el buffer empieza después de lo pedido: se usa desde su inicio
        self.assertEqual(mr.recorte(100, 90, 130), (0.0, 30.0))

    def test_duracion_minima(self):
        self.assertEqual(mr.recorte(100, 150, 140)[1], 1.0)


class VaciarTest(unittest.TestCase):
    def test_evento_en_curso_se_corta_en_ahora(self):
        p = plan()
        p.evento("inicio", 100)
        self.assertEqual(p.vaciar(130), [(90, 130)])
        self.assertEqual(p.vaciar(200), [])               # queda vacío

    def test_evento_cerrado_esperando_su_post_roll(self):
        p = plan()
        p.evento("inicio", 100)
        p.evento("fin", 110)
        self.assertEqual(p.vaciar(118), [(90, 118)])      # post-roll hasta 125, cortado

    def test_pendientes_y_actual(self):
        p = plan()
        p.evento("inicio", 100)
        p.evento("fin", 110)
        p.evento("inicio", 200)                           # cierra el anterior
        self.assertEqual(p.vaciar(205), [(90, 125), (190, 205)])

    def test_evento_largo_se_trocea(self):
        p = plan(maximo=50)
        p.evento("inicio", 100)
        self.assertEqual(p.vaciar(200), [(90, 140), (140, 190), (190, 200)])

    def test_sin_eventos(self):
        self.assertEqual(plan().vaciar(100), [])


class SeleccionTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.d, True))
        self.t0 = time.mktime((2025, 1, 1, 12, 0, 0, 0, 0, -1))

    def segmento(self, offset):
        ruta = os.path.join(self.d, time.strftime(mr.FORMATO_SEGMENTO + ".ts",
                            time.localtime(self.t0 + offset)))
        open(ruta, "w").close()
        os.utime(ruta, (self.t0 + offset + 10, self.t0 + offset + 10))
        return ruta

    def test_selecciona_los_que_cubren_la_ventana(self):
        segs = [self.segmento(o) for o in (0, 10, 20, 30, 40)]
        # 15..32 toca los segmentos de 10, 20 y 30
        self.assertEqual(mr.seleccionar_segmentos(self.d, self.t0 + 15, self.t0 + 32),
                         segs[1:4])

    def test_ventana_fuera_del_buffer(self):
        self.segmento(0)
        self.assertEqual(mr.seleccionar_segmentos(self.d, self.t0 + 500, self.t0 + 600), [])

    def test_inicio_anterior_al_buffer_usa_lo_que_hay(self):
        segs = [self.segmento(o) for o in (100, 110)]
        self.assertEqual(mr.seleccionar_segmentos(self.d, self.t0, self.t0 + 115), segs)

    def test_ignora_nombres_ajenos(self):
        self.segmento(0)
        open(os.path.join(self.d, "basura.ts"), "w").close()
        self.assertEqual(len(mr.seleccionar_segmentos(self.d, self.t0, self.t0 + 5)), 1)

    def test_nombre_del_clip(self):
        self.assertEqual(mr.nombre_clip("Sala", self.t0), "Sala_20250101_120000.mp4")


def duracion_y_flujos(ruta):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                        "format=duration:stream=codec_type,codec_name", "-of",
                        "compact=nk=1:p=0", ruta], capture_output=True, text=True)
    lineas = r.stdout.replace("|", " ").split()
    dur = float([x for x in lineas if x.replace(".", "").isdigit()][-1])
    flujos = sorted(x for x in lineas if x in ("h264", "aac"))
    return dur, flujos


@unittest.skipUnless(HAY_FFMPEG, "requiere ffmpeg y ffprobe")
class ArmadoRealTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.d, True))
        self.t0 = time.mktime((2025, 1, 1, 12, 0, 0, 0, 0, -1))
        crudo = os.path.join(self.d, "crudo")
        os.mkdir(crudo)
        r = subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x90:rate=10",
             "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=8000", "-t", "30",
             # fotogramas clave cada 2 s, como las cámaras Tapo
             "-c:v", "libx264", "-g", "20", "-force_key_frames", "expr:gte(t,n_forced*2)",
             "-c:a", "aac", "-f", "segment", "-segment_time", "10",
             "-segment_format", "mpegts", os.path.join(crudo, "s%d.ts")],
            capture_output=True, text=True)
        if r.returncode:
            self.skipTest("este ffmpeg no puede generar video de prueba: " + r.stderr[-200:])
        self.buffer = os.path.join(self.d, "buffer")
        os.mkdir(self.buffer)
        for i in range(3):
            nombre = time.strftime(mr.FORMATO_SEGMENTO + ".ts",
                                   time.localtime(self.t0 + 10 * i))
            destino = os.path.join(self.buffer, nombre)
            shutil.copy(os.path.join(crudo, f"s{i}.ts"), destino)
            os.utime(destino, (self.t0 + 10 * i + 10,) * 2)
        self.salida = os.path.join(self.d, "clips")

    def test_clip_con_audio_y_video(self):
        ruta = mr.armar_clip("Sala", self.buffer, self.t0 + 5, self.t0 + 15, self.salida)
        self.assertEqual(os.path.basename(ruta), "Sala_20250101_120005.mp4")
        dur, flujos = duracion_y_flujos(ruta)
        self.assertEqual(flujos, ["aac", "h264"])
        # recortado: de 5 - 1 s de margen a 15 (antes, segmentos enteros: 20 s)
        self.assertAlmostEqual(dur, 11, delta=0.6)
        self.assertEqual(os.listdir(self.salida), ["Sala_20250101_120005.mp4"])

    def test_recorte_a_mitad_de_segmento(self):
        ruta = mr.armar_clip("Sala", self.buffer, self.t0 + 13, self.t0 + 24, self.salida)
        dur, flujos = duracion_y_flujos(ruta)
        self.assertEqual(flujos, ["aac", "h264"])
        self.assertAlmostEqual(dur, 12, delta=0.6)    # de 12 a 24

    def test_primer_fotograma_decodifica(self):
        ruta = mr.armar_clip("Sala", self.buffer, self.t0 + 13, self.t0 + 24, self.salida)
        r = subprocess.run(["ffmpeg", "-v", "error", "-i", ruta, "-frames:v", "3", "-f", "null", "-"],
                           capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stderr.strip()), (0, ""))

    def test_nombre_repetido_no_sobrescribe(self):
        a = mr.armar_clip("Sala", self.buffer, self.t0, self.t0 + 5, self.salida)
        b = mr.armar_clip("Sala", self.buffer, self.t0, self.t0 + 5, self.salida)
        self.assertNotEqual(a, b)
        self.assertTrue(os.path.exists(a) and os.path.exists(b))

    def test_sin_segmentos_devuelve_none(self):
        self.assertIsNone(mr.armar_clip("Sala", self.buffer, self.t0 + 900,
                                        self.t0 + 950, self.salida))

    def test_ffmpeg_que_falla_no_deja_archivos_temporales(self):
        self.assertIsNone(mr.armar_clip("Sala", self.buffer, self.t0 + 5, self.t0 + 15,
                                        self.salida, ffmpeg="false"))
        self.assertEqual(os.listdir(self.salida), [])


class ArmadorHiloTest(unittest.TestCase):
    def test_arma_cuando_esta_listo(self):
        llamadas = []
        p = mr.PlanificadorClips(0, 0, 100, 0)
        ahora = time.time()
        p.evento("inicio", ahora - 3)
        p.evento("fin", ahora - 2)
        parar = threading.Event()
        a = mr.ArmadorClips("Sala", {"CLIPS_DIR": "/tmp/x"}, "/tmp/b", p, parar,
                            armar=lambda *args: llamadas.append(args))
        a.start()
        time.sleep(2.2)
        parar.set()
        a.join(3)
        self.assertEqual(len(llamadas), 1)
        self.assertEqual(llamadas[0][0], "Sala")
        self.assertFalse(a.is_alive())


class ArmadorAlPararTest(unittest.TestCase):
    def test_guarda_el_evento_en_curso_al_parar(self):
        llamadas, orden = [], []
        p = mr.PlanificadorClips(10, 15, 120, 20)
        ahora = time.time()
        p.evento("inicio", ahora - 5)                     # movimiento todavía en curso
        parar = threading.Event()
        a = mr.ArmadorClips("Sala", {"CLIPS_DIR": "/tmp/x"}, "/tmp/b", p, parar,
                            armar=lambda *args: (orden.append("armar"), llamadas.append(args))[1] and None,
                            esperar_buffer=lambda: orden.append("buffer"))
        a.start()
        time.sleep(1.2)
        self.assertEqual(llamadas, [])                    # en marcha: aún no
        parar.set()
        a.join(5)
        self.assertFalse(a.is_alive())
        self.assertEqual(orden, ["buffer", "armar"])      # primero espera a ffmpeg
        desde, hasta = llamadas[0][2], llamadas[0][3]
        self.assertAlmostEqual(desde, ahora - 15, delta=0.01)
        self.assertAlmostEqual(hasta, time.time(), delta=3)

    def test_sin_nada_pendiente_no_espera_al_buffer(self):
        esperado = []
        parar = threading.Event()
        a = mr.ArmadorClips("Sala", {"CLIPS_DIR": "/tmp/x"}, "/tmp/b",
                            mr.PlanificadorClips(10, 15, 120, 20), parar,
                            armar=lambda *a: None, esperar_buffer=lambda: esperado.append(1))
        a.start()
        parar.set()
        a.join(5)
        self.assertEqual(esperado, [])


class ConfigClipsTest(unittest.TestCase):
    BASE = 'CAM_USER="u"\nCAM_PASS="p"\nCAMERAS=("S|1.1.1.1")\n'

    def cfg(self, extra=""):
        return mr.validar_config(mr.parsear_config(self.BASE + extra))

    def test_defecto_valido(self):
        c = self.cfg()
        self.assertGreaterEqual(c["BUFFER_SECONDS"],
                                c["MAX_CLIP_SECONDS"] + 3 * c["SEGMENT_SECONDS"])

    def test_buffer_insuficiente_para_el_clip_maximo(self):
        with self.assertRaisesRegex(mr.ConfigError, "BUFFER_SECONDS"):
            self.cfg("BUFFER_SECONDS=100\n")

    def test_maximo_menor_que_pre_mas_post(self):
        with self.assertRaisesRegex(mr.ConfigError, "MAX_CLIP_SECONDS"):
            self.cfg("MAX_CLIP_SECONDS=20\n")


if __name__ == "__main__":
    unittest.main()
