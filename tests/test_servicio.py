import configparser
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

RAIZ = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, RAIZ)
import motion_recorder as mr  # noqa: E402

BASE = 'CAM_USER="u"\nCAM_PASS="p"\nCAMERAS=("S|1.1.1.1")\n'


class VigilanteTest(unittest.TestCase):
    def vigilante(self, horas=2):
        est = mr.EstadoCamara()
        est.ultimo_clip = 1000.0
        return mr.VigilanteClips("Sala", horas, est, threading.Event()), est

    def test_no_avisa_antes_del_plazo(self):
        v, _ = self.vigilante()
        with mock.patch.object(mr, "avisar") as aviso:
            v.revisar(ahora=1000 + 2 * 3600)
        aviso.assert_not_called()

    def test_avisa_una_vez_por_episodio_y_se_rearma(self):
        v, est = self.vigilante()
        with mock.patch.object(mr, "avisar") as aviso:
            v.revisar(ahora=1000 + 3 * 3600)
            v.revisar(ahora=1000 + 4 * 3600)
            self.assertEqual(aviso.call_count, 1)
            self.assertIn("3 h", aviso.call_args[0][0])
            est.ultimo_clip = 1000 + 4 * 3600          # llega un clip
            v.revisar(ahora=1000 + 4 * 3600 + 60)
            v.revisar(ahora=1000 + 7 * 3600)           # nuevo episodio
            self.assertEqual(aviso.call_count, 2)

    def test_el_armador_registra_el_ultimo_clip(self):
        plan = mr.PlanificadorClips(0, 0, 100, 0)
        ahora = time.time()
        plan.evento("inicio", ahora - 3)
        plan.evento("fin", ahora - 2)
        est = mr.EstadoCamara()
        est.ultimo_clip = 0
        parar = threading.Event()
        with tempfile.NamedTemporaryFile(suffix=".mp4") as f:
            a = mr.ArmadorClips("Sala", {"CLIPS_DIR": "/tmp/x"}, "/tmp/b", plan, parar,
                                armar=lambda *args: f.name, estado=est)
            a.start()
            time.sleep(2.2)
            parar.set()
            a.join(3)
        self.assertGreater(est.ultimo_clip, ahora)


class NotificarSubidaTest(unittest.TestCase):
    def subir(self, notificar):
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(d, True))
        clip = os.path.join(d, "Sala_20250101_120000.mp4")
        with open(clip, "wb") as f:
            f.write(b"x" * 100)
        os.utime(clip, (time.time() - 60,) * 2)
        falso = os.path.join(d, "rclone_ok")
        with open(falso, "w") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(falso, 0o755)
        cfg = {"RCLONE_REMOTE": "gdrive:X", "CLIPS_DIR": d, "NOTIFY_UPLOAD": notificar}
        s = mr.SubidorDrive(cfg, threading.Event(), rclone=falso)
        with mock.patch.object(mr, "avisar") as aviso:
            s.procesar_cola()
        return aviso

    def test_desactivado_por_defecto(self):
        self.subir(0).assert_not_called()

    def test_activado_avisa_con_el_nombre_del_clip(self):
        aviso = self.subir(1)
        aviso.assert_called_once()
        self.assertIn("Sala_20250101_120000.mp4", aviso.call_args[0][0])


class ConfigServicioTest(unittest.TestCase):
    def test_valores_por_defecto(self):
        cfg = mr.validar_config(mr.parsear_config(BASE))
        self.assertEqual((cfg["NOTIFY_UPLOAD"], cfg["NO_CLIPS_ALERT_HOURS"]), (0, 0))

    def test_notify_upload_invalido(self):
        with self.assertRaisesRegex(mr.ConfigError, "NOTIFY_UPLOAD"):
            mr.validar_config(mr.parsear_config(BASE + "NOTIFY_UPLOAD=2\n"))

    def test_el_ejemplo_del_repo_sigue_siendo_valido(self):
        with open(os.path.join(RAIZ, "recorder.conf.example"), encoding="utf-8") as f:
            mr.validar_config(mr.parsear_config(f.read()))


class UnidadSystemdTest(unittest.TestCase):
    def setUp(self):
        self.ruta = os.path.join(RAIZ, "systemd", "motion-recorder.service")
        self.u = configparser.ConfigParser(strict=False, interpolation=None)
        self.u.optionxform = str
        self.u.read(self.ruta, encoding="utf-8")

    def test_reinicio_automatico_y_apagado_ordenado(self):
        s = self.u["Service"]
        self.assertEqual(s["Restart"], "on-failure")
        self.assertEqual(s["KillSignal"], "SIGTERM")
        self.assertEqual(self.u["Install"]["WantedBy"], "default.target")
        self.assertIn("network-online.target", self.u["Unit"]["After"])

    def test_no_contiene_secretos_ni_rutas_de_otro_usuario(self):
        with open(self.ruta, encoding="utf-8") as f:
            texto = f.read().lower()
        for prohibido in ("pass", "secret", "token", "/home/"):
            self.assertNotIn(prohibido, texto)

    def test_el_script_que_ejecuta_existe(self):
        exec_start = self.u["Service"]["ExecStart"].split()
        self.assertTrue(exec_start[-1].endswith("/Projects/motion-recorder/motion_recorder.py"))
        self.assertTrue(os.access(os.path.join(RAIZ, "motion_recorder.py"), os.X_OK))

    @unittest.skipUnless(shutil.which("systemd-analyze"), "requiere systemd-analyze")
    def test_systemd_la_valida_sin_avisos(self):
        r = subprocess.run(["systemd-analyze", "--user", "verify", self.ruta],
                           capture_output=True, text=True)
        self.assertEqual(r.stderr.strip(), "")
        self.assertEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main()
