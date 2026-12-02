import os
import shutil
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import motion_recorder as mr  # noqa: E402

BASE = 'CAM_USER="u"\nCAM_PASS="p"\nCAMERAS=("Sala|10.0.0.5")\n'
HAY_RCLONE = shutil.which("rclone")


def cfg_con(extra):
    return mr.validar_config(mr.parsear_config(BASE + extra))


class RemotoTest(unittest.TestCase):
    def test_remotos_validos(self):
        for r in ("gdrive:MotionRecorder", "gdrive:a/b", "/var/clips/motion"):
            mr.validar_remoto(r)

    def test_remotos_peligrosos_se_rechazan(self):
        for r in ("gdrive:", "gdrive:/", "gdrive", ":carpeta", "/", "/tmp",
                  "gdrive:a/../b", "/var/../etc/x"):
            with self.assertRaises(mr.ConfigError, msg=r):
                mr.validar_remoto(r)

    def test_validacion_desde_el_config(self):
        with self.assertRaisesRegex(mr.ConfigError, "carpeta"):
            cfg_con('RCLONE_REMOTE="gdrive:"\n')


class RutasTest(unittest.TestCase):
    def test_destino_por_camara_y_fecha(self):
        self.assertEqual(
            mr.destino_remoto("gdrive:MotionRecorder/", "Sala_20251231_235959.mp4"),
            "gdrive:MotionRecorder/Sala/2025-12-31")
        self.assertEqual(
            mr.destino_remoto("gdrive:X", "Sala_Comedor_20250101_000000_2.mp4"),
            "gdrive:X/Sala_Comedor/2025-01-01")

    def test_nombres_no_validos(self):
        for n in ("foto.jpg", "Sala_2025.mp4", "Sala_20250101_000000.mp4.part"):
            self.assertIsNone(mr.destino_remoto("gdrive:X", n))

    def test_clasificacion_de_errores(self):
        c = mr.clasificar_error_rclone
        self.assertEqual(c("googleapi: Error 403: storageQuotaExceeded"), "cuota")
        self.assertEqual(c("oauth2: cannot fetch token: invalid_grant"), "auth")
        self.assertEqual(c("Failed to create file system: didn't find section in config file"), "config")
        self.assertEqual(c("dial tcp: lookup www.googleapis.com: no such host"), "red")
        self.assertEqual(c("context deadline exceeded"), "red")

    def test_espera_creciente(self):
        self.assertEqual([mr.espera_subida(n) for n in (1, 2, 3)], [30, 60, 120])
        self.assertEqual(mr.espera_subida(99), mr.ESPERA_SUBIDA_MAX)


class ColaTest(unittest.TestCase):
    def test_orden_y_filtros(self):
        with tempfile.TemporaryDirectory() as d:
            ahora = time.time()

            def crear(nombre, edad):
                r = os.path.join(d, nombre)
                open(r, "w").close()
                os.utime(r, (ahora - edad, ahora - edad))

            crear("Sala_20250101_000002.mp4", 10)
            crear("Sala_20250101_000001.mp4", 50)
            crear("Sala_20250101_000003.mp4", 0)           # recién escrito
            crear("Sala_20250101_000004.mp4.part", 100)    # incompleto
            crear("Sala_20250101_000004.mp4.lista", 100)
            crear("notas.txt", 100)
            self.assertEqual([os.path.basename(r) for r in mr.listar_cola(d, ahora)],
                             ["Sala_20250101_000001.mp4", "Sala_20250101_000002.mp4"])

    def test_carpeta_inexistente(self):
        self.assertEqual(mr.listar_cola("/tmp/no-existe-mr-cola"), [])


class SubidorBase(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.d, True))
        self.cola = os.path.join(self.d, "cola")
        os.mkdir(self.cola)
        self.clip = os.path.join(self.cola, "Sala_20250101_120000.mp4")
        with open(self.clip, "wb") as f:
            f.write(os.urandom(4096))
        os.utime(self.clip, (time.time() - 60,) * 2)

    def subidor(self, remoto, rclone="rclone"):
        cfg = {"RCLONE_REMOTE": remoto, "CLIPS_DIR": self.cola}
        return mr.SubidorDrive(cfg, threading.Event(), rclone=rclone,
                               espera=lambda n: 1, pausa_grave=7)

    def rclone_falso(self, mensaje, codigo=1):
        ruta = os.path.join(self.d, "rclone_falso")
        with open(ruta, "w") as f:
            f.write(f"#!/bin/sh\necho '{mensaje}' >&2\nexit {codigo}\n")
        os.chmod(ruta, 0o755)
        return ruta


@unittest.skipUnless(HAY_RCLONE, "requiere rclone")
class SubidaRealLocalTest(SubidorBase):
    def test_sube_y_borra_el_local(self):
        remoto = os.path.join(self.d, "drive", "motion")
        s = self.subidor(remoto)
        with open(self.clip, "rb") as f:
            original = f.read()
        self.assertEqual(s.procesar_cola(), 0)
        destino = os.path.join(remoto, "Sala", "2025-01-01", "Sala_20250101_120000.mp4")
        with open(destino, "rb") as f:
            self.assertEqual(f.read(), original)
        self.assertFalse(os.path.exists(self.clip))

    def test_clip_ya_subido_no_se_duplica_y_se_limpia(self):
        remoto = os.path.join(self.d, "drive", "motion")
        s = self.subidor(remoto)
        shutil.copy2(self.clip, self.clip + ".copia")
        s.procesar_cola()
        shutil.move(self.clip + ".copia", self.clip)   # reaparece (borrado fallido)
        s.procesar_cola()
        carpeta = os.path.join(remoto, "Sala", "2025-01-01")
        self.assertEqual(os.listdir(carpeta), ["Sala_20250101_120000.mp4"])
        self.assertFalse(os.path.exists(self.clip))

    def test_remoto_inexistente_no_borra(self):
        s = self.subidor("noexiste:Carpeta")
        with mock.patch.object(mr, "avisar") as aviso:
            espera = s.procesar_cola()
        self.assertEqual(espera, 7)
        self.assertTrue(os.path.exists(self.clip))
        aviso.assert_called_once()


class SubidaFallosTest(SubidorBase):
    def test_sin_red_conserva_el_clip_y_reintenta_con_espera(self):
        s = self.subidor("gdrive:X", self.rclone_falso("dial tcp: no such host"))
        with mock.patch.object(mr, "avisar") as aviso:
            self.assertEqual(s.procesar_cola(), 1)
            self.assertEqual(s.procesar_cola(), 1)
            aviso.assert_not_called()
            s.procesar_cola()
            aviso.assert_called_once()      # al tercer fallo seguido
            s.procesar_cola()
            aviso.assert_called_once()      # sin repetir avisos
        self.assertTrue(os.path.exists(self.clip))

    def test_se_sube_al_volver_la_red(self):
        s = self.subidor("gdrive:X", self.rclone_falso("no such host"))
        with mock.patch.object(mr, "avisar"):
            s.procesar_cola()
            self.assertTrue(os.path.exists(self.clip))
            s.rclone = self.rclone_falso("", 0)
            self.assertEqual(s.procesar_cola(), 0)
        self.assertFalse(os.path.exists(self.clip))
        self.assertEqual(s.fallos, 0)

    def test_fallo_de_autenticacion_avisa_y_no_borra(self):
        s = self.subidor("gdrive:X", self.rclone_falso("oauth2: invalid_grant"))
        with mock.patch.object(mr, "avisar") as aviso:
            self.assertEqual(s.procesar_cola(), 7)
        aviso.assert_called_once()
        self.assertIn("autenticación", aviso.call_args[0][0])
        self.assertTrue(os.path.exists(self.clip))

    def test_rclone_ausente(self):
        s = self.subidor("gdrive:X", "/no/existe/rclone")
        with mock.patch.object(mr, "avisar"):
            self.assertEqual(s.procesar_cola(), 7)
        self.assertTrue(os.path.exists(self.clip))

    def test_los_mensajes_no_filtran_credenciales(self):
        s = self.subidor("gdrive:X", self.rclone_falso("fallo"))
        with mock.patch.object(mr, "avisar") as aviso:
            s.procesar_cola()
        self.assertNotIn("CAM_PASS", str(aviso.call_args_list))

    def test_parar_interrumpe_una_subida_lenta(self):
        ruta = os.path.join(self.d, "lento")
        with open(ruta, "w") as f:
            f.write("#!/bin/sh\nsleep 30\n")
        os.chmod(ruta, 0o755)
        s = self.subidor("gdrive:X", ruta)
        t0 = time.time()
        threading.Timer(1, s.parar.set).start()
        ok, tipo, _ = s.subir(self.clip)
        self.assertFalse(ok)
        self.assertLess(time.time() - t0, 10)
        self.assertTrue(os.path.exists(self.clip))


class ComprobarDriveTest(unittest.TestCase):
    def test_carpeta_local(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(mr.comprobar_drive(os.path.join(d, "a", "b"))[0])

    def test_remoto_que_falla(self):
        with tempfile.TemporaryDirectory() as d:
            ruta = os.path.join(d, "rclone_falso")
            with open(ruta, "w") as f:
                f.write("#!/bin/sh\necho 'oauth2: invalid_grant' >&2\nexit 1\n")
            os.chmod(ruta, 0o755)
            ok, detalle = mr.comprobar_drive("gdrive:X", rclone=ruta)
        self.assertFalse(ok)
        self.assertTrue(detalle.startswith("auth"))


if __name__ == "__main__":
    unittest.main()
