"""Cifrado de clips con un remoto rclone crypt (sobre carpetas locales)."""

import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import motion_recorder as mr  # noqa: E402
import panel  # noqa: E402

HAY_RCLONE = shutil.which("rclone")
BASE = 'CAM_USER="u"\nCAM_PASS="p"\nCAMERAS=("Sala|10.0.0.5")\n'


def cfg_de(extra):
    return mr.validar_config(mr.parsear_config(BASE + extra))


class ConfigCifradoTest(unittest.TestCase):
    def test_sin_cifrado_por_defecto(self):
        c = cfg_de('RCLONE_REMOTE="gdrive:X"\n')
        self.assertEqual((c["ENCRYPT_CLIPS"], c["RCLONE_CRYPT_REMOTE"]), (0, ""))
        self.assertEqual([d["nombre"] for d in c["DESTINOS"]], ["normal"])
        self.assertEqual(c["DESTINO_SUBIDA"], "gdrive:X")

    def test_remoto_cifrado_vacio_es_valido(self):
        self.assertEqual(cfg_de('RCLONE_CRYPT_REMOTE=""\n')["RCLONE_CRYPT_REMOTE"], "")

    def test_activar_y_desactivar(self):
        extra = 'RCLONE_REMOTE="gdrive:X"\nRCLONE_CRYPT_REMOTE="cifrado:Y"\n'
        c = cfg_de(extra + "ENCRYPT_CLIPS=1\n")
        self.assertEqual(c["DESTINO_SUBIDA"], "cifrado:Y")
        self.assertEqual([d["cifrado"] for d in c["DESTINOS"]], [False, True])
        c = cfg_de(extra + "ENCRYPT_CLIPS=0\n")
        self.assertEqual(c["DESTINO_SUBIDA"], "gdrive:X")
        # desactivado: el destino cifrado sigue listándose y limpiándose
        self.assertEqual(len(c["DESTINOS"]), 2)

    def test_errores(self):
        for extra, texto in (
                ("ENCRYPT_CLIPS=1\n", "RCLONE_CRYPT_REMOTE"),
                ("ENCRYPT_CLIPS=2\n", "0 o 1"),
                ('RCLONE_REMOTE="g:X"\nRCLONE_CRYPT_REMOTE="g:X"\n', "distinto"),
                ('RCLONE_CRYPT_REMOTE="cifrado:"\n', "carpeta")):
            with self.assertRaisesRegex(mr.ConfigError, texto, msg=extra):
                cfg_de(extra)


@unittest.skipUnless(HAY_RCLONE, "requiere rclone")
class CifradoRealTest(unittest.TestCase):
    """Remoto crypt `prueba:` sobre una carpeta local, con un rclone.conf temporal."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.d, True))
        self.enc = os.path.join(self.d, "enc")
        self.normal = os.path.join(self.d, "drive", "normal")
        os.makedirs(self.enc)
        os.makedirs(self.normal)
        conf = os.path.join(self.d, "rclone.conf")
        ofuscar = lambda t: subprocess.run(["rclone", "obscure", t], capture_output=True,
                                           text=True, check=True).stdout.strip()
        with open(conf, "w") as f:
            f.write(f"[prueba]\ntype = crypt\nremote = {self.enc}\n"
                    f"password = {ofuscar('clave-de-prueba')}\npassword2 = {ofuscar('sal')}\n\n"
                    f"[enclaro]\ntype = alias\nremote = {self.d}/claro\n")
        os.chmod(conf, 0o600)
        p = mock.patch.dict(os.environ, {"RCLONE_CONFIG": conf, "XDG_RUNTIME_DIR": self.d,
                                         "XDG_STATE_HOME": self.d})
        p.start()
        self.addCleanup(p.stop)
        self.cola = os.path.join(self.d, "cola")
        os.makedirs(self.cola)

    def cfg(self, cifrar=1, cripto="prueba:TapoCameras"):
        return cfg_de(f'RCLONE_REMOTE="{self.normal}"\nRCLONE_CRYPT_REMOTE="{cripto}"\n'
                      f'ENCRYPT_CLIPS={cifrar}\nCLIPS_DIR="{self.cola}"\n')

    def clip(self, nombre="Sala_20261204_100000.mp4", edad=60):
        ruta = os.path.join(self.cola, nombre)
        with open(ruta, "wb") as f:
            f.write(b"VIDEO-EN-CLARO " * 2000)
        os.utime(ruta, (time.time() - edad,) * 2)
        return ruta

    def subidor(self, cfg, rclone="rclone"):
        return mr.SubidorDrive(cfg, threading.Event(), rclone=rclone,
                               espera=lambda n: 1, pausa_grave=7)

    def contenido_enc(self):
        datos = b""
        for raiz, _, archivos in os.walk(self.enc):
            for a in archivos:
                with open(os.path.join(raiz, a), "rb") as f:
                    datos += f.read()
        return datos

    def test_sube_cifrado_verifica_y_borra_el_local(self):
        ruta = self.clip()
        s = self.subidor(self.cfg())
        with mock.patch.object(mr, "avisar"):
            self.assertEqual(s.procesar_cola(), 0)
        self.assertFalse(os.path.exists(ruta))
        datos = self.contenido_enc()
        self.assertTrue(datos)
        self.assertNotIn(b"VIDEO-EN-CLARO", datos)                 # contenido cifrado
        nombres = " ".join(n for _, ds, fs in os.walk(self.enc) for n in ds + fs)
        self.assertNotIn("Sala", nombres)                            # nombres cifrados
        self.assertEqual(os.listdir(self.normal), [])                # nada en claro
        listado = mr.listar_remoto("prueba:TapoCameras")
        self.assertEqual([a["ruta"] for a in listado], ["Sala/2026-12-04/Sala_20261204_100000.mp4"])

    def test_desactivado_sube_en_claro(self):
        self.clip()
        with mock.patch.object(mr, "avisar"):
            self.subidor(self.cfg(cifrar=0)).procesar_cola()
        self.assertTrue(os.path.exists(os.path.join(
            self.normal, "Sala", "2026-12-04", "Sala_20261204_100000.mp4")))
        self.assertEqual(self.contenido_enc(), b"")

    def test_remoto_que_no_es_crypt_no_sube_nada(self):
        ruta = self.clip()
        s = self.subidor(self.cfg(cripto="enclaro:TapoCameras"))
        with mock.patch.object(mr, "avisar") as aviso:
            self.assertEqual(s.procesar_cola(), 7)
        self.assertTrue(os.path.exists(ruta))
        self.assertFalse(os.path.exists(os.path.join(self.d, "claro")))
        self.assertIn("configuración", aviso.call_args[0][0])

    def test_si_falla_la_verificacion_no_se_borra_el_local(self):
        envoltorio = os.path.join(self.d, "rclone_sin_cryptcheck")
        with open(envoltorio, "w") as f:
            f.write('#!/bin/sh\nif [ "$1" = cryptcheck ]; then echo "1 differences found" >&2; exit 1; fi\n'
                    'exec rclone "$@"\n')
        os.chmod(envoltorio, 0o755)
        ruta = self.clip()
        with mock.patch.object(mr, "avisar"):
            espera = self.subidor(self.cfg(), rclone=envoltorio).procesar_cola()
        self.assertGreater(espera, 0)
        self.assertTrue(os.path.exists(ruta))

    def test_retencion_en_los_dos_destinos(self):
        viejo_n = os.path.join(self.normal, "Sala", "2026-11-20", "Sala_20261120_100000.mp4")
        os.makedirs(os.path.dirname(viejo_n))
        with open(viejo_n, "wb") as f:
            f.write(b"x")
        os.utime(viejo_n, (time.time() - 10 * 86400,) * 2)
        self.clip("Sala_20261120_110000.mp4", edad=10 * 86400)    # cifrado y viejo
        self.clip("Sala_20261204_100000.mp4")                      # cifrado y nuevo
        cfg = self.cfg()
        with mock.patch.object(mr, "avisar"):
            s = self.subidor(cfg)
            s.procesar_cola()
            s.procesar_cola()
        r = mr.RetencionDiaria(cfg, threading.Event(), estado=os.path.join(self.d, "ret"))
        with mock.patch("sys.stderr"):
            self.assertEqual(r.pasada(), mr.INTERVALO_RETENCION)
        self.assertFalse(os.path.exists(viejo_n))
        quedan = [a["ruta"] for a in mr.listar_remoto("prueba:TapoCameras")]
        self.assertEqual(quedan, ["Sala/2026-12-04/Sala_20261204_100000.mp4"])

    def test_panel_lista_reproduce_y_borra_en_los_dos(self):
        claro = os.path.join(self.normal, "Sala", "2026-12-04", "Sala_20261204_090000.mp4")
        os.makedirs(os.path.dirname(claro))
        with open(claro, "wb") as f:
            f.write(b"c" * 500)
        original = None
        ruta = self.clip()
        with open(ruta, "rb") as f:
            original = f.read()
        with mock.patch.object(mr, "avisar"):
            self.subidor(self.cfg()).procesar_cola()
        conf = os.path.join(self.d, "conf", "recorder.conf")
        os.makedirs(os.path.dirname(conf))
        with open(conf, "w") as f:
            f.write(BASE + f'RCLONE_REMOTE="{self.normal}"\nRCLONE_CRYPT_REMOTE="prueba:TapoCameras"\n'
                           "ENCRYPT_CLIPS=1\n")
        os.chmod(conf, 0o600)
        pn = panel.Panel(conf)
        srv = panel.crear_servidor(pn, 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        puerto = srv.server_address[1]

        def pedir(metodo, ruta, cuerpo=None, extra=None):
            c = http.client.HTTPConnection("127.0.0.1", puerto, timeout=30)
            h = {"Host": f"127.0.0.1:{puerto}", "Cookie": f"{panel.COOKIE}={pn.token}"}
            h.update(extra or {})
            c.request(metodo, ruta, body=cuerpo, headers=h)
            r = c.getresponse()
            d = r.read()
            c.close()
            return r.status, d

        st, d = pedir("GET", "/api/config")
        self.assertEqual(json.loads(d)["cifrado"], {"disponible": True, "activo": True})
        st, d = pedir("GET", "/api/clips")
        clips = {(c["destino"], c["cifrado"]): c for c in json.loads(d)["clips"]}
        self.assertEqual(set(clips), {("normal", False), ("cifrado", True)})
        cif = clips[("cifrado", True)]
        st, d = pedir("GET", f"/api/video?ruta={cif['ruta']}&destino=cifrado")
        self.assertEqual((st, d), (200, original))                   # descifrado al vuelo
        st, d = pedir("GET", f"/api/video?ruta={cif['ruta']}&destino=cifrado",
                      extra={"Range": "bytes=100-199"})
        self.assertEqual((st, d), (206, original[100:200]))
        # el mismo nombre en el otro destino no existe: 404
        st, _ = pedir("GET", f"/api/video?ruta={cif['ruta']}&destino=normal")
        self.assertEqual(st, 404)
        st, _ = pedir("POST", "/api/clips/borrar",
                      json.dumps({"ruta": cif["ruta"], "destino": "cifrado"}), {"X-Panel": "1"})
        self.assertEqual(st, 200)
        self.assertEqual(mr.listar_remoto("prueba:TapoCameras"), [])
        self.assertTrue(os.path.exists(claro))
        # interruptor: desactivar y volver a activar
        for v in (0, 1):
            st, d = pedir("POST", "/api/config", json.dumps({"ENCRYPT_CLIPS": v}), {"X-Panel": "1"})
            self.assertEqual(st, 200, d)
            self.assertEqual(json.loads(d)["config"]["cifrado"]["activo"], bool(v))
            self.assertEqual(mr.cargar_config(conf)["ENCRYPT_CLIPS"], v)
        st, _ = pedir("POST", "/api/config", json.dumps({"ENCRYPT_CLIPS": True}), {"X-Panel": "1"})
        self.assertEqual(st, 400)

    def test_panel_no_deja_activar_sin_remoto_cifrado(self):
        conf = os.path.join(self.d, "solo.conf")
        with open(conf, "w") as f:
            f.write(BASE + f'RCLONE_REMOTE="{self.normal}"\n')
        os.chmod(conf, 0o600)
        with self.assertRaisesRegex(mr.ConfigError, "RCLONE_CRYPT_REMOTE"):
            panel.guardar_config(conf, {"ENCRYPT_CLIPS": 1})
        self.assertEqual(mr.cargar_config(conf)["ENCRYPT_CLIPS"], 0)


if __name__ == "__main__":
    unittest.main()
