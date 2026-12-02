import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import motion_recorder as mr  # noqa: E402

EJEMPLO = os.path.join(os.path.dirname(__file__), "..", "recorder.conf.example")

BASE = '''CAM_USER="u"
CAM_PASS="p"
CAMERAS=(
    "Sala|10.0.0.5"
)
'''


def cfg_de(texto):
    return mr.validar_config(mr.parsear_config(texto))


class ParserTest(unittest.TestCase):
    def test_ejemplo_del_repo(self):
        with open(EJEMPLO, encoding="utf-8") as f:
            cfg = cfg_de(f.read())
        self.assertEqual(cfg["CAMERAS"], {"Sala": "192.168.1.12"})
        self.assertEqual(cfg["MOTION_THRESHOLD"], 8)
        self.assertEqual(cfg["RCLONE_REMOTE"], "gdrive:MotionRecorder")

    def test_comentarios_y_comillas(self):
        c = mr.parsear_config('A="x # no es comentario"  # sí\nB=\'a b\'\nC=5\n')
        self.assertEqual(c, {"A": "x # no es comentario", "B": "a b", "C": "5"})

    def test_no_ejecuta_nada(self):
        c = mr.parsear_config('A="$(touch /tmp/pwned_mr) `id` $HOME"\n')
        self.assertEqual(c["A"], "$(touch /tmp/pwned_mr) `id` $HOME")
        self.assertFalse(os.path.exists("/tmp/pwned_mr"))

    def test_arreglo_en_una_linea_y_multilinea(self):
        self.assertEqual(mr.parsear_config('X=("a|1" "b|2")')["X"], ["a|1", "b|2"])
        self.assertEqual(mr.parsear_config('X=(\n "a|1"\n # c\n "b|2" # d\n)\n')["X"],
                         ["a|1", "b|2"])

    def test_errores_de_sintaxis(self):
        for malo in ('A="sin cerrar', "basura", "A=(\n 'x'", "A=b c", "A=1\nA=2"):
            with self.assertRaises(mr.ConfigError, msg=malo):
                mr.parsear_config(malo)


class ValidacionTest(unittest.TestCase):
    def test_faltante_obligatoria(self):
        with self.assertRaisesRegex(mr.ConfigError, "CAM_PASS"):
            cfg_de('CAM_USER="u"\nCAMERAS=("S|1.1.1.1")\n')

    def test_entero_invalido(self):
        with self.assertRaisesRegex(mr.ConfigError, "CAM_PORT"):
            cfg_de(BASE + "CAM_PORT=abc\n")
        with self.assertRaisesRegex(mr.ConfigError, "CAM_PORT"):
            cfg_de(BASE + "CAM_PORT=70000\n")

    def test_camara_mal_formada(self):
        with self.assertRaisesRegex(mr.ConfigError, "Título|IP"):
            cfg_de('CAM_USER="u"\nCAM_PASS="p"\nCAMERAS=("Sala")\n')

    def test_camara_inexistente(self):
        cfg = cfg_de(BASE)
        with self.assertRaisesRegex(mr.ConfigError, "Cocina.*Sala"):
            mr.seleccionar_camaras(cfg, "Cocina")
        self.assertEqual(mr.seleccionar_camaras(cfg, "Sala"), {"Sala": "10.0.0.5"})

    def test_archivo_inexistente(self):
        with self.assertRaisesRegex(mr.ConfigError, "no existe"):
            mr.cargar_config("/tmp/no-existe-motion-recorder.conf")


class UrlTest(unittest.TestCase):
    def test_enmascara_y_escapa(self):
        cfg = cfg_de('CAM_USER="u@x"\nCAM_PASS="p:/ss#"\nCAMERAS=("S|1.2.3.4")\n')
        real = mr.construir_url(cfg, "1.2.3.4", "stream1")
        self.assertEqual(real, "rtsp://u%40x:p%3A%2Fss%23@1.2.3.4:554/stream1")
        masc = mr.construir_url(cfg, "1.2.3.4", "stream2", enmascarar=True)
        self.assertEqual(masc, "rtsp://u%40x:***@1.2.3.4:554/stream2")


class CheckTest(unittest.TestCase):
    def ejecutar(self, args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            codigo = mr.main(args)
        return codigo, out.getvalue(), err.getvalue()

    def conf_temporal(self, texto):
        f = tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False)
        f.write(texto)
        f.close()
        os.chmod(f.name, 0o600)
        self.addCleanup(os.unlink, f.name)
        return f.name

    def test_check_no_imprime_la_contrasena(self):
        ruta = self.conf_temporal(BASE.replace('"p"', '"secretisima"'))
        with mock.patch.object(mr, "sondear_rtsp", return_value=(True, "RTSP/1.0 200 OK")), \
             mock.patch.object(mr, "comprobar_drive", return_value=(True, "ok")), \
             mock.patch.object(mr.shutil, "which", return_value="/usr/bin/x"):
            codigo, out, err = self.ejecutar(["--config", ruta, "--check"])
        self.assertEqual(codigo, 0)
        self.assertIn("rtsp://u:***@10.0.0.5:554/stream1", out)
        self.assertNotIn("secretisima", out + err)

    def test_comando_ausente(self):
        ruta = self.conf_temporal(BASE)
        with mock.patch.object(mr, "sondear_rtsp", return_value=(True, "ok")), \
             mock.patch.object(mr, "comprobar_drive", return_value=(True, "ok")), \
             mock.patch.object(mr.shutil, "which", return_value=None):
            codigo, out, _ = self.ejecutar(["--config", ruta, "--check"])
        self.assertEqual(codigo, 1)
        self.assertIn("[FALLA] rclone", out)

    def test_camara_sin_respuesta(self):
        ruta = self.conf_temporal(BASE)
        with mock.patch.object(mr, "sondear_rtsp", return_value=(False, "sin conexión")), \
             mock.patch.object(mr, "comprobar_drive", return_value=(True, "ok")), \
             mock.patch.object(mr.shutil, "which", return_value="/usr/bin/x"):
            codigo, out, _ = self.ejecutar(["--config", ruta, "--check"])
        self.assertEqual(codigo, 1)
        self.assertIn("[FALLA] sin conexión", out)

    def test_config_faltante_da_error_claro(self):
        codigo, _, err = self.ejecutar(["--config", "/tmp/nada-mr.conf", "--check"])
        self.assertEqual(codigo, 1)
        self.assertIn("no existe el archivo de configuración", err)

    def test_camara_inexistente(self):
        ruta = self.conf_temporal(BASE)
        codigo, _, err = self.ejecutar(["--config", ruta, "--camera", "Cocina", "--check"])
        self.assertEqual(codigo, 1)
        self.assertIn("'Cocina' no existe", err)


class SondeoTest(unittest.TestCase):
    def test_puerto_cerrado(self):
        ok, detalle = mr.sondear_rtsp("127.0.0.1", 1, timeout=1)
        self.assertFalse(ok)
        self.assertIn("sin conexión", detalle)


if __name__ == "__main__":
    unittest.main()
