import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import motion_recorder as mr  # noqa: E402

BASE = '''CAM_USER="u"
CAM_PASS="p@ss"
CAMERAS=("Sala|10.0.0.5")
'''


def cfg_base(extra=""):
    return mr.validar_config(mr.parsear_config(BASE + extra))


class LimpiezaTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.d, True))

    def crear(self, nombre, edad):
        ruta = os.path.join(self.d, nombre + ".ts")
        open(ruta, "w").close()
        t = time.time() - edad
        os.utime(ruta, (t, t))
        return ruta

    def test_borra_solo_los_viejos(self):
        viejo = self.crear("20250101_000000", 200)
        nuevo = self.crear("20250101_000100", 5)
        self.assertEqual(mr.limpiar_segmentos(self.d, 90, 50), 1)
        self.assertFalse(os.path.exists(viejo))
        self.assertTrue(os.path.exists(nuevo))

    def test_tope_de_archivos(self):
        for i in range(10):
            self.crear(f"20250101_00000{i}", 1)
        self.assertEqual(mr.limpiar_segmentos(self.d, 90, 4), 6)
        self.assertEqual(len(mr.listar_segmentos(self.d)), 4)
        # se conservan los más recientes por nombre
        self.assertTrue(mr.listar_segmentos(self.d)[-1].endswith("000009.ts"))

    def test_ignora_otros_archivos(self):
        otro = os.path.join(self.d, "notas.txt")
        open(otro, "w").close()
        os.utime(otro, (0, 0))
        mr.limpiar_segmentos(self.d, 1, 1)
        self.assertTrue(os.path.exists(otro))


class ComandoTest(unittest.TestCase):
    def test_comando(self):
        cmd = mr.comando_ffmpeg(cfg_base(), "rtsp://x", "/run/b")
        self.assertIn("-c:v", cmd)
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
        self.assertEqual(cmd[cmd.index("-c:a") + 1], "aac")
        self.assertEqual(cmd[cmd.index("-use_wallclock_as_timestamps") + 1], "1")
        self.assertLess(cmd.index("-use_wallclock_as_timestamps"), cmd.index("-i"))
        self.assertEqual(cmd[cmd.index("-segment_time") + 1], "10")
        self.assertEqual(cmd[cmd.index("-rtsp_transport") + 1], "tcp")
        self.assertTrue(cmd[-1].startswith("/run/b/%Y%m%d_%H%M%S"))

    def test_carpeta_en_runtime_dir_y_privada(self):
        with tempfile.TemporaryDirectory() as rt, \
             mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": rt}):
            ruta = mr.carpeta_buffer("Sala/../x")
            self.assertTrue(ruta.startswith(rt))
            self.assertEqual(os.path.dirname(ruta), os.path.join(rt, "motion-recorder"))
            self.assertNotIn("/", os.path.basename(ruta))
            self.assertEqual(stat.S_IMODE(os.stat(ruta).st_mode), 0o700)

    def test_espera_creciente_con_tope(self):
        self.assertEqual([mr.espera_reintento(n) for n in (1, 2, 3, 4)], [5, 10, 20, 40])
        self.assertEqual(mr.espera_reintento(50), mr.ESPERA_MAX)

    def test_validacion_del_buffer(self):
        with self.assertRaisesRegex(mr.ConfigError, "BUFFER_SECONDS"):
            cfg_base("BUFFER_SECONDS=20\n")


class SupervisorTest(unittest.TestCase):
    def setUp(self):
        self.rt = tempfile.mkdtemp()
        p = mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": self.rt})
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(lambda: __import__("shutil").rmtree(self.rt, True))

    def crear(self, script, **kw):
        return mr.GrabadorBuffer("Sala", "10.0.0.5", cfg_base(), threading.Event(),
                                 comando=lambda: ["sh", "-c", script],
                                 espera=lambda n: 0, pausa_auth=0, **kw)

    def test_reinicia_ffmpeg_cuando_muere(self):
        g = self.crear("echo x >> %s/arranques; exit 1" % self.rt)
        with mock.patch.object(mr, "avisar"):
            hilo = threading.Thread(target=g.ejecutar)
            hilo.start()
            time.sleep(2.5)
            g.parar.set()
            hilo.join(5)
        with open(os.path.join(self.rt, "arranques")) as f:
            self.assertGreater(len(f.readlines()), 3)

    def test_se_detiene_tras_fallos_de_autenticacion(self):
        g = self.crear("echo '401 Unauthorized' >&2; exit 1")
        with mock.patch.object(mr, "avisar") as aviso:
            g.ejecutar()
        self.assertEqual(g.fallos_auth, mr.MAX_FALLOS_AUTH)
        aviso.assert_called_once()

    def test_la_contrasena_no_llega_al_log(self):
        g = self.crear("true")
        self.assertEqual(g._limpiar_texto("url rtsp://u:p@ss@h y p%40ss"),
                         "url rtsp://u:***@h y ***")

    def test_parar_termina_el_proceso(self):
        g = self.crear("sleep 60")
        hilo = threading.Thread(target=g.ejecutar)
        hilo.start()
        time.sleep(1)
        g.parar.set()
        hilo.join(10)
        self.assertFalse(hilo.is_alive())


if __name__ == "__main__":
    unittest.main()
