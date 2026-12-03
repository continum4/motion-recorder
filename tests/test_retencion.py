import io
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import motion_recorder as mr  # noqa: E402

HAY_RCLONE = shutil.which("rclone")
DIA = 86400


class FechasTest(unittest.TestCase):
    def test_formatos_de_rclone(self):
        base = mr.hora_modificacion("2026-12-02T22:43:47Z")
        self.assertAlmostEqual(mr.hora_modificacion("2026-12-02T22:43:47.547Z"), base + 0.547, 3)
        self.assertAlmostEqual(mr.hora_modificacion("2026-12-02T22:43:47.547123456Z"),
                               base + 0.547123, 5)
        self.assertEqual(mr.hora_modificacion("2026-12-02T16:43:47-06:00"), base)

    def test_tamano_humano(self):
        self.assertEqual(mr.tamano_humano(500), "500 B")
        self.assertEqual(mr.tamano_humano(5253495), "5.0 MB")


class ConfigRetencionTest(unittest.TestCase):
    BASE = 'CAM_USER="u"\nCAM_PASS="p"\nCAMERAS=("S|1.1.1.1")\n'

    def test_valores_peligrosos(self):
        for extra, clave in (("RETENTION_DAYS=0\n", "RETENTION_DAYS"),
                             ("LOCAL_QUEUE_MAX_MB=10\n", "LOCAL_QUEUE_MAX_MB")):
            with self.assertRaisesRegex(mr.ConfigError, clave):
                mr.validar_config(mr.parsear_config(self.BASE + extra))


@unittest.skipUnless(HAY_RCLONE, "requiere rclone")
class RetencionRealTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.d, True))
        self.remoto = os.path.join(self.d, "drive", "motion")
        self.ahora = time.time()

    def crear(self, rel, dias, contenido=b"x" * 100):
        ruta = os.path.join(self.remoto, rel)
        os.makedirs(os.path.dirname(ruta), exist_ok=True)
        with open(ruta, "wb") as f:
            f.write(contenido)
        t = self.ahora - dias * DIA
        os.utime(ruta, (t, t))
        return ruta

    def test_borra_solo_lo_vencido(self):
        viejo = self.crear("Sala/2026-11-01/a.mp4", 10)
        justo = self.crear("Sala/2026-11-20/b.mp4", 6.9)
        nuevo = self.crear("Sala/2026-12-02/c.mp4", 0)
        res = mr.aplicar_retencion(self.remoto, 7, ahora=self.ahora)
        self.assertEqual((res["total"], res["viejos"], res["borrado"]), (3, 1, True))
        self.assertFalse(os.path.exists(viejo))
        self.assertTrue(os.path.exists(justo) and os.path.exists(nuevo))

    def test_quita_carpetas_vacias_y_conserva_la_raiz(self):
        self.crear("Sala/2026-11-01/a.mp4", 10)
        self.crear("Sala/2026-12-02/c.mp4", 0)
        mr.aplicar_retencion(self.remoto, 7, ahora=self.ahora)
        self.assertFalse(os.path.exists(os.path.join(self.remoto, "Sala", "2026-11-01")))
        self.assertTrue(os.path.isdir(os.path.join(self.remoto, "Sala", "2026-12-02")))

        self.crear("Sala/2026-11-02/d.mp4", 10)
        shutil.rmtree(os.path.join(self.remoto, "Sala"))
        self.crear("Otra/2026-11-01/e.mp4", 10)
        mr.aplicar_retencion(self.remoto, 7, ahora=self.ahora)
        self.assertTrue(os.path.isdir(self.remoto))   # la raíz nunca se borra

    def test_no_toca_archivos_que_no_son_clips(self):
        ajeno = self.crear("Sala/2026-11-01/notas.txt", 30)
        self.crear("Sala/2026-11-01/a.mp4", 30)
        mr.aplicar_retencion(self.remoto, 7, ahora=self.ahora)
        self.assertTrue(os.path.exists(ajeno))

    def test_simulacion_no_borra_nada(self):
        viejo = self.crear("Sala/2026-11-01/a.mp4", 10)
        res = mr.aplicar_retencion(self.remoto, 7, simular=True, ahora=self.ahora)
        self.assertEqual(res["viejos"], 1)
        self.assertFalse(res["borrado"])
        self.assertEqual(res["rutas"], ["Sala/2026-11-01/a.mp4"])
        self.assertTrue(os.path.exists(viejo))

    def test_remoto_que_aun_no_existe(self):
        res = mr.aplicar_retencion(self.remoto, 7, ahora=self.ahora)
        self.assertEqual((res["total"], res["viejos"]), (0, 0))

    def test_limite_exacto_de_dias(self):
        # 7 días y unos segundos: vencido. 6 días 23 h: se conserva.
        vencido = self.crear("S/a.mp4", 7 + 60 / DIA)
        vigente = self.crear("S/b.mp4", 7 - 3600 / DIA)
        mr.aplicar_retencion(self.remoto, 7, ahora=self.ahora)
        self.assertFalse(os.path.exists(vencido))
        self.assertTrue(os.path.exists(vigente))

    def test_status_cuenta_vencidos(self):
        self.crear("Sala/2026-11-01/a.mp4", 10, b"x" * 2048)
        self.crear("Sala/2026-12-02/b.mp4", 0, b"x" * 1024)
        cola = os.path.join(self.d, "cola")
        os.mkdir(cola)
        cfg = {"RCLONE_REMOTE": self.remoto, "RETENTION_DAYS": 7,
               "CLIPS_DIR": cola, "LOCAL_QUEUE_MAX_MB": 2048}
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.dict(os.environ, {"XDG_STATE_HOME": self.d}):
            self.assertEqual(mr.comando_status(cfg), 0)
        texto = out.getvalue()
        self.assertIn("clips         : 2", texto)
        self.assertIn("vencidos 1", texto)
        self.assertIn("pendientes    : 0", texto)

    def test_comando_retencion_con_dry_run(self):
        viejo = self.crear("Sala/2026-11-01/a.mp4", 10)
        cfg = {"RCLONE_REMOTE": self.remoto, "RETENTION_DAYS": 7}
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(mr.comando_retencion(cfg, simular=True), 0)
        self.assertIn("se borraría: Sala/2026-11-01/a.mp4", out.getvalue())
        self.assertTrue(os.path.exists(viejo))


class FallosRetencionTest(unittest.TestCase):
    def falso(self, d, mensaje):
        ruta = os.path.join(d, "rclone_falso")
        with open(ruta, "w") as f:
            f.write(f"#!/bin/sh\necho '{mensaje}' >&2\nexit 1\n")
        os.chmod(ruta, 0o755)
        return ruta

    def test_error_de_rclone_se_clasifica_y_no_borra(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(mr.ErrorRclone) as cm:
                mr.aplicar_retencion("gdrive:X", 7, rclone=self.falso(d, "oauth2: invalid_grant"))
        self.assertEqual(cm.exception.tipo, "auth")

    def test_comando_retencion_informa_el_error(self):
        with tempfile.TemporaryDirectory() as d:
            err = io.StringIO()
            with redirect_stderr(err):
                codigo = mr.comando_retencion(
                    {"RCLONE_REMOTE": "gdrive:X", "RETENTION_DAYS": 7}, False,
                    rclone=self.falso(d, "no such host"))
        self.assertEqual(codigo, 1)
        self.assertIn("red", err.getvalue())


class TopeColaTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.d, True))
        self.ahora = time.time()

    def clip(self, n, mb, edad):
        ruta = os.path.join(self.d, f"Sala_20251201_0000{n:02d}.mp4")
        with open(ruta, "wb") as f:
            f.write(b"x" * int(mb * 1024 * 1024))
        os.utime(ruta, (self.ahora - edad,) * 2)
        return os.path.basename(ruta)

    def test_borra_los_mas_viejos_hasta_bajar_del_tope(self):
        a = self.clip(1, 30, 300)
        b = self.clip(2, 30, 200)
        c = self.clip(3, 30, 100)
        self.assertEqual(mr.aplicar_tope_cola(self.d, 70), [a])
        self.assertEqual(sorted(os.listdir(self.d)), [b, c])

    def test_bajo_el_tope_no_borra_nada(self):
        self.clip(1, 10, 300)
        self.assertEqual(mr.aplicar_tope_cola(self.d, 100), [])

    def test_conserva_siempre_el_mas_reciente(self):
        self.clip(1, 10, 300)
        nuevo = self.clip(2, 80, 100)     # solo él ya supera el tope
        self.assertEqual(len(mr.aplicar_tope_cola(self.d, 50)), 1)
        self.assertEqual(os.listdir(self.d), [nuevo])

    def test_incluye_clips_recien_escritos_y_no_toca_parciales(self):
        self.clip(1, 30, 300)
        self.clip(2, 30, 0)
        parcial = os.path.join(self.d, "Sala_20251201_000009.mp4.part")
        open(parcial, "w").close()
        mr.aplicar_tope_cola(self.d, 40)
        self.assertTrue(os.path.exists(parcial))

    def test_el_subidor_avisa_una_vez(self):
        for n in range(3):
            self.clip(n, 30, 300 - n)
        cfg = {"RCLONE_REMOTE": "gdrive:X", "CLIPS_DIR": self.d, "LOCAL_QUEUE_MAX_MB": 50}
        s = mr.SubidorDrive(cfg, threading.Event())
        with mock.patch.object(mr, "avisar") as aviso:
            self.assertEqual(len(s.aplicar_tope()), 2)
            self.clip(5, 30, 1)
            self.clip(6, 30, 0)
            s.aplicar_tope()
        aviso.assert_called_once()


class DiariaTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.d, True))
        self.estado = os.path.join(self.d, "estado", "retencion")
        self.cfg = {"RCLONE_REMOTE": "gdrive:X", "RETENTION_DAYS": 7}

    def hilo(self, aplicar):
        return mr.RetencionDiaria(self.cfg, threading.Event(), estado=self.estado,
                                  primera=10, intervalo=1000, reintento=50, aplicar=aplicar)

    def test_primera_vez_espera_el_arranque(self):
        self.assertEqual(self.hilo(None).espera_inicial(), 10)

    def test_se_acuerda_de_la_ultima_pasada(self):
        mr.guardar_ultima_retencion(self.estado, 5000)
        h = self.hilo(None)
        self.assertEqual(h.espera_inicial(ahora=5300), 700)    # faltan 700 s
        self.assertEqual(h.espera_inicial(ahora=9000), 10)     # ya tocaba
        self.assertEqual(os.stat(os.path.dirname(self.estado)).st_mode & 0o777, 0o700)

    def test_pasada_correcta_guarda_estado(self):
        res = {"total": 3, "viejos": 1, "bytes": 5, "borrado": True, "rutas": []}
        h = self.hilo(lambda *a, **k: res)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(h.pasada(), 1000)
        self.assertIsNotNone(mr.leer_ultima_retencion(self.estado))

    def test_fallo_avisa_una_vez_y_reintenta(self):
        def falla(*a, **k):
            raise mr.ErrorRclone("auth", "invalid_grant")
        h = self.hilo(falla)
        with redirect_stderr(io.StringIO()), mock.patch.object(mr, "avisar") as aviso:
            self.assertEqual(h.pasada(), 50)
            self.assertEqual(h.pasada(), 50)
        aviso.assert_called_once()
        self.assertIsNone(mr.leer_ultima_retencion(self.estado))

    def test_estado_corrupto_se_ignora(self):
        os.makedirs(os.path.dirname(self.estado))
        with open(self.estado, "w") as f:
            f.write("basura")
        self.assertIsNone(mr.leer_ultima_retencion(self.estado))


class CliTest(unittest.TestCase):
    def test_dry_run_solo_con_retention(self):
        with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as f:
            f.write('CAM_USER="u"\nCAM_PASS="p"\nCAMERAS=("S|1.1.1.1")\n')
        os.chmod(f.name, 0o600)
        self.addCleanup(os.unlink, f.name)
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(mr.main(["--config", f.name, "--dry-run"]), 1)
        self.assertIn("--retention", err.getvalue())


if __name__ == "__main__":
    unittest.main()
