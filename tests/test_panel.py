import http.client
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

RAIZ = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, RAIZ)
import motion_recorder as mr  # noqa: E402
import panel  # noqa: E402

HAY_RCLONE = shutil.which("rclone")

CONF = '''# Credenciales
CAM_USER="usuario"
CAM_PASS="secreto-que-no-debe-salir"
CAMERAS=(
    "Sala|10.0.0.5"
    "Entrada|10.0.0.6"
)
MOTION_THRESHOLD=8     # sensibilidad
MOTION_CONFIRM=3       # frames
RCLONE_REMOTE="{remoto}"
'''


class EdicionTest(unittest.TestCase):
    def test_escalar_conserva_comentario(self):
        t = panel.reemplazar_clave("A=1\nMOTION_THRESHOLD=8     # sensibilidad\nB=2\n",
                                   "MOTION_THRESHOLD", valor=20)
        self.assertEqual(t, "A=1\nMOTION_THRESHOLD=20     # sensibilidad\nB=2\n")

    def test_clave_ausente_se_anade(self):
        self.assertEqual(panel.reemplazar_clave("A=1", "PRE_ROLL", valor=5), "A=1\nPRE_ROLL=5\n")

    def test_lista_multilinea_y_en_una_linea(self):
        t = 'X=1\nMOTION_MASKS=(\n    "Sala|0,0,1,1"  # c\n)\nY=2\n'
        n = panel.reemplazar_clave(t, "MOTION_MASKS", lista=["Sala|1,2,3,4", "Sala|5,5,5,5"])
        self.assertEqual(n, 'X=1\nMOTION_MASKS=(\n    "Sala|1,2,3,4"\n    "Sala|5,5,5,5"\n)\nY=2\n')
        n = panel.reemplazar_clave('MOTION_MASKS=("a|1")\nY=2\n', "MOTION_MASKS", lista=[])
        self.assertEqual(n, "MOTION_MASKS=(\n)\nY=2\n")

    def test_comillas_en_el_nombre_de_camara(self):
        self.assertIn('"Sala \\"A\\"|5"', panel.bloque_lista("X", ['Sala "A"|5']))

    def test_tipos_y_camaras_invalidos(self):
        cams = {"Sala": "1"}
        for cambios in ({"MOTION_THRESHOLD": "8"}, {"MOTION_THRESHOLD": True},
                        {"umbrales": {"Cocina": 5}}, {"umbrales": {"Sala": 1.5}},
                        {"mascaras": {"Sala": [[1, 2, 3]]}}, {"mascaras": {"Sala": "x"}}):
            with self.assertRaises(mr.ConfigError, msg=cambios):
                panel.aplicar_cambios("", cambios, cams)


class GuardarTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.d, True))
        self.ruta = os.path.join(self.d, "recorder.conf")
        with open(self.ruta, "w") as f:
            f.write(CONF.format(remoto="gdrive:X"))
        os.chmod(self.ruta, 0o600)

    def leer(self):
        with open(self.ruta) as f:
            return f.read()

    def test_guarda_y_conserva_lo_demas(self):
        cfg = panel.guardar_config(self.ruta, {
            "MOTION_THRESHOLD": 15, "umbrales": {"Entrada": 30},
            "mascaras": {"Sala": [[70, 0, 30, 40]]}})
        self.assertEqual(cfg["MOTION_THRESHOLD"], 15)
        self.assertEqual(cfg["UMBRALES"], {"Entrada": 30})
        self.assertEqual(cfg["MASCARAS"], {"Sala": [(70, 0, 30, 40)]})
        texto = self.leer()
        self.assertIn('CAM_PASS="secreto-que-no-debe-salir"', texto)
        self.assertIn("# Credenciales", texto)
        self.assertIn("MOTION_CONFIRM=3       # frames", texto)
        self.assertEqual(stat.S_IMODE(os.stat(self.ruta).st_mode), 0o600)

    def test_valor_invalido_no_toca_el_archivo(self):
        antes = self.leer()
        for cambios in ({"MOTION_THRESHOLD": 0}, {"mascaras": {"Sala": [[0, 0, 100, 100]]}},
                        {"umbrales": {"Sala": 5000}}):
            with self.assertRaises(mr.ConfigError):
                panel.guardar_config(self.ruta, cambios)
        self.assertEqual(self.leer(), antes)
        self.assertEqual([n for n in os.listdir(self.d) if n.endswith(".tmp")], [])

    def test_config_publica_sin_credenciales(self):
        pub = panel.config_publica(mr.cargar_config(self.ruta))
        texto = json.dumps(pub)
        for prohibido in ("secreto", "usuario", "CAM_", "10.0.0.5", "gdrive"):
            self.assertNotIn(prohibido, texto)
        self.assertEqual(pub["camaras"], ["Sala", "Entrada"])


class RangoTest(unittest.TestCase):
    def test_rangos(self):
        r = panel.rango_pedido
        self.assertIsNone(r(None, 100))
        self.assertEqual(r("bytes=0-", 100), (0, 99))
        self.assertEqual(r("bytes=10-19", 100), (10, 19))
        self.assertEqual(r("bytes=90-500", 100), (90, 99))
        self.assertEqual(r("bytes=-10", 100), (90, 99))
        for malo in ("bytes=100-", "bytes=20-10", "bytes=-", "items=0-1", "bytes=-0"):
            with self.assertRaises(ValueError, msg=malo):
                r(malo, 100)


class EventosTest(unittest.TestCase):
    def test_lee_eventos_y_asocia_el_clip(self):
        lineas = [
            {"__REALTIME_TIMESTAMP": "1700000000000000",
             "MESSAGE": "[Entrada] movimiento FIN 08:40:56 (duración 5 s, nivel máximo 50‰, umbral 8‰)"},
            {"__REALTIME_TIMESTAMP": "1700000030000000",
             "MESSAGE": "[Entrada] clip guardado: /home/x/clips/Entrada_20261204_084041.mp4 (41 s, 5.3 MB)"},
            {"__REALTIME_TIMESTAMP": "1700000040000000", "MESSAGE": "[Sala] buffer en /run/x"},
            {"__REALTIME_TIMESTAMP": "1700000050000000", "MESSAGE": [1, 2, 3]},
        ]
        ev = panel.leer_eventos(journal="\n".join(json.dumps(l) for l in lineas) + "\nbasura")
        self.assertEqual(len(ev), 1)
        self.assertEqual((ev[0]["camara"], ev[0]["nivel_max"], ev[0]["umbral"]), ("Entrada", 50, 8))
        self.assertEqual(ev[0]["clip"], "Entrada_20261204_084041.mp4")
        self.assertEqual(ev[0]["t"], 1700000000)


class ServidorTest(unittest.TestCase):
    """Servidor real en un puerto libre, con 'Drive' en una carpeta local."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.d, True))
        self.remoto = os.path.join(self.d, "drive", "motion")
        clip = os.path.join(self.remoto, "Sala", "2026-12-04", "Sala_20261204_100000.mp4")
        os.makedirs(os.path.dirname(clip))
        self.contenido = bytes(range(256)) * 40     # 10240 bytes
        with open(clip, "wb") as f:
            f.write(self.contenido)
        self.ruta_conf = os.path.join(self.d, "conf", "recorder.conf")
        os.makedirs(os.path.dirname(self.ruta_conf))
        with open(self.ruta_conf, "w") as f:
            f.write(CONF.format(remoto=self.remoto))
        os.chmod(self.ruta_conf, 0o600)
        p = mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": self.d})
        p.start()
        self.addCleanup(p.stop)
        self.panel = panel.Panel(self.ruta_conf)
        self.servidor = panel.crear_servidor(self.panel, 0)
        self.puerto = self.servidor.server_address[1]
        hilo = threading.Thread(target=self.servidor.serve_forever, daemon=True)
        hilo.start()
        self.addCleanup(self.servidor.server_close)
        self.addCleanup(self.servidor.shutdown)

    def pedir(self, metodo, ruta, cuerpo=None, cabeceras=None, cookie=True, host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.puerto, timeout=30)
        h = {"Host": host or f"127.0.0.1:{self.puerto}"}
        if cookie:
            h["Cookie"] = f"{panel.COOKIE}={self.panel.token}"
        h.update(cabeceras or {})
        c.request(metodo, ruta, body=cuerpo, headers=h)
        r = c.getresponse()
        datos = r.read()
        c.close()
        return r, datos

    def test_token_y_cookie(self):
        self.assertEqual(stat.S_IMODE(os.stat(panel.ruta_token(self.ruta_conf)).st_mode), 0o600)
        r, _ = self.pedir("GET", "/", cookie=False)
        self.assertEqual(r.status, 401)
        r, _ = self.pedir("GET", "/?token=malo", cookie=False)
        self.assertEqual(r.status, 401)
        r, _ = self.pedir("GET", f"/?token={self.panel.token}", cookie=False)
        self.assertEqual(r.status, 303)
        cookie = r.getheader("Set-Cookie")
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertIn("Max-Age=2592000", cookie)
        r, datos = self.pedir("GET", "/")
        self.assertEqual(r.status, 200)
        self.assertIn(b"motion-recorder", datos)
        self.assertIn("default-src 'self'", r.getheader("Content-Security-Policy"))

    def test_host_ajeno_rechazado(self):
        r, _ = self.pedir("GET", "/api/config", host="evil.example:80")
        self.assertEqual(r.status, 421)

    def test_estaticos_solo_lista_cerrada(self):
        self.assertEqual(self.pedir("GET", "/static/app.js")[0].status, 200)
        for ruta in ("/static/../panel.py", "/static/panel.py", "/static/%2e%2e/panel.py"):
            self.assertEqual(self.pedir("GET", ruta)[0].status, 404, ruta)

    def test_api_nunca_devuelve_credenciales(self):
        for ruta in ("/api/config", "/api/estado", "/api/clips"):
            r, datos = self.pedir("GET", ruta)
            self.assertEqual(r.status, 200, ruta)
            for prohibido in (b"secreto", b"usuario", b"10.0.0.5"):
                self.assertNotIn(prohibido, datos, ruta)

    def test_post_exige_cabecera_y_origen(self):
        cuerpo = json.dumps({"MOTION_THRESHOLD": 12})
        r, _ = self.pedir("POST", "/api/config", cuerpo)
        self.assertEqual(r.status, 403)
        r, _ = self.pedir("POST", "/api/config", cuerpo,
                          {"X-Panel": "1", "Origin": "http://evil.example"})
        self.assertEqual(r.status, 403)
        r, _ = self.pedir("POST", "/api/config", cuerpo, {"X-Panel": "1"}, cookie=False)
        self.assertEqual(r.status, 401)
        r, datos = self.pedir("POST", "/api/config", cuerpo,
                              {"X-Panel": "1", "Origin": f"http://127.0.0.1:{self.puerto}"})
        self.assertEqual(r.status, 200, datos)
        self.assertEqual(mr.cargar_config(self.ruta_conf)["MOTION_THRESHOLD"], 12)

    def test_post_invalido_devuelve_el_error(self):
        r, datos = self.pedir("POST", "/api/config", json.dumps({"MOTION_THRESHOLD": 0}),
                              {"X-Panel": "1"})
        self.assertEqual(r.status, 400)
        self.assertIn("MOTION_THRESHOLD", json.loads(datos)["error"])
        r, _ = self.pedir("POST", "/api/config", "x" * (panel.MAX_CUERPO + 1), {"X-Panel": "1"})
        self.assertEqual(r.status, 413)

    @unittest.skipUnless(HAY_RCLONE, "requiere rclone")
    def test_clips_y_video_con_rangos(self):
        r, datos = self.pedir("GET", "/api/clips")
        clips = json.loads(datos)["clips"]
        self.assertEqual(len(clips), 1)
        self.assertEqual((clips[0]["camara"], clips[0]["fecha"], clips[0]["hora"]),
                         ("Sala", "2026-12-04", "10:00:00"))
        ruta = "/api/video?ruta=" + clips[0]["ruta"]
        r, datos = self.pedir("GET", ruta)
        self.assertEqual((r.status, datos), (200, self.contenido))
        r, datos = self.pedir("GET", ruta, cabeceras={"Range": "bytes=100-199"})
        self.assertEqual(r.status, 206)
        self.assertEqual(r.getheader("Content-Range"), "bytes 100-199/10240")
        self.assertEqual(datos, self.contenido[100:200])
        r, _ = self.pedir("GET", ruta, cabeceras={"Range": "bytes=99999-"})
        self.assertEqual(r.status, 416)
        r, _ = self.pedir("GET", ruta + "&descargar=1")
        self.assertIn("attachment", r.getheader("Content-Disposition"))

    @unittest.skipUnless(HAY_RCLONE, "requiere rclone")
    def test_video_fuera_del_listado_rechazado(self):
        for ruta in ("../conf/recorder.conf", "Sala/2026-12-04/otro.mp4", "/etc/passwd"):
            r, _ = self.pedir("GET", "/api/video?ruta=" + ruta)
            self.assertEqual(r.status, 404, ruta)

    def crear_clips(self, *nombres):
        for n in nombres:
            ruta = os.path.join(self.remoto, "Sala", "2026-12-04", n)
            with open(ruta, "wb") as f:
                f.write(b"x" * 100)

    def borrar(self, rutas, cabeceras=None):
        r, datos = self.pedir("POST", "/api/clips/borrar", json.dumps({"rutas": rutas}),
                              cabeceras if cabeceras is not None else {"X-Panel": "1"})
        return r.status, (json.loads(datos) if datos else None)

    @unittest.skipUnless(HAY_RCLONE, "requiere rclone")
    def test_borra_solo_los_pedidos_y_limpia_carpetas(self):
        self.crear_clips("Sala_20261204_110000.mp4", "Sala_20261204_120000.mp4")
        otro = os.path.join(self.remoto, "Entrada", "2026-12-03", "Entrada_20261203_080000.mp4")
        os.makedirs(os.path.dirname(otro))
        with open(otro, "wb") as f:
            f.write(b"y")
        codigo, r = self.borrar(["Sala/2026-12-04/Sala_20261204_110000.mp4",
                                 "Entrada/2026-12-03/Entrada_20261203_080000.mp4"])
        self.assertEqual(codigo, 200, r)
        self.assertEqual(len(r["borrados"]), 2)
        quedan = sorted(os.listdir(os.path.join(self.remoto, "Sala", "2026-12-04")))
        self.assertEqual(quedan, ["Sala_20261204_100000.mp4", "Sala_20261204_120000.mp4"])
        self.assertFalse(os.path.exists(os.path.join(self.remoto, "Entrada")))
        self.assertTrue(os.path.isdir(self.remoto))
        r, datos = self.pedir("GET", "/api/clips")
        self.assertEqual(len(json.loads(datos)["clips"]), 2)
        self.assertEqual([n for n in os.listdir(mr.carpeta_entradas()) if n.startswith("borrar-")], [])

    @unittest.skipUnless(HAY_RCLONE, "requiere rclone")
    def test_no_borra_rutas_fuera_del_listado(self):
        ajeno = os.path.join(self.remoto, "notas.txt")
        with open(ajeno, "w") as f:
            f.write("no tocar")
        codigo, r = self.borrar(["notas.txt", "../conf/recorder.conf", "Sala/2026-12-04/x.mp4"])
        self.assertEqual(codigo, 404)
        self.assertTrue(os.path.exists(ajeno))
        self.assertTrue(os.path.exists(self.ruta_conf))
        codigo, r = self.borrar(["Sala/2026-12-04/Sala_20261204_100000.mp4", "notas.txt"])
        self.assertEqual((codigo, len(r["borrados"]), r["rechazados"]), (200, 1, ["notas.txt"]))
        self.assertTrue(os.path.exists(ajeno))

    def test_borrado_exige_cabecera_y_formato(self):
        self.assertEqual(self.borrar(["a"], cabeceras={})[0], 403)
        for cuerpo in ({}, {"rutas": "a"}, {"rutas": []}, {"rutas": [1]}):
            r, _ = self.pedir("POST", "/api/clips/borrar", json.dumps(cuerpo), {"X-Panel": "1"})
            self.assertEqual(r.status, 400, cuerpo)
        r, _ = self.pedir("POST", "/api/clips/borrar",
                          json.dumps({"rutas": ["a"] * (panel.MAX_BORRAR + 1)}), {"X-Panel": "1"})
        self.assertEqual(r.status, 413)

    def test_imagen_de_camara_desconocida(self):
        self.assertEqual(self.pedir("GET", "/api/imagen/Cocina")[0].status, 404)
        self.assertEqual(self.pedir("GET", "/api/imagen/Sala")[0].status, 503)  # sin buffer

    def test_estado_lee_lo_que_escribe_el_servicio(self):
        mr.escribir_estado_camara("Sala", {"t": time.time(), "niveles": [3, 9], "umbral": 8,
                                           "en_evento": True, "brillo": 100, "negro": False})
        r, datos = self.pedir("GET", "/api/estado")
        e = json.loads(datos)["camaras"]
        self.assertEqual(e["Sala"]["niveles"], [3, 9])
        self.assertLess(e["Sala"]["edad"], 5)
        self.assertIsNone(e["Entrada"])


if __name__ == "__main__":
    unittest.main()
