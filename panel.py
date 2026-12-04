#!/usr/bin/env python3
"""Panel web de motion-recorder (solo en esta máquina, 127.0.0.1).

Vistas:
- Detector: nivel de movimiento en vivo, sensibilidad global y por cámara,
  zonas ignoradas sobre una imagen de la cámara y reinicio del servicio.
- Clips: los clips guardados en Drive, con reproducción en el navegador.

Solo biblioteca estándar. Lee el estado que escribe el servicio en
$XDG_RUNTIME_DIR/motion-recorder/estado/ y usa ffmpeg y rclone como el servicio.
Nunca devuelve CAM_PASS ni otras credenciales.
"""

import argparse
import hmac
import http.cookies
import json
import mimetypes
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit

import motion_recorder as mr

RAIZ = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(RAIZ, "panel_web")
ESTATICOS = {"index.html", "app.js", "tema.js", "styles.css", "favicon.svg"}
COOKIE = "mr_panel"
SERVICIO = "motion-recorder"
CACHE_CLIPS = 30        # s
CACHE_IMAGEN = 5        # s
MAX_CUERPO = 64 * 1024  # bytes de un POST
MAX_EVENTOS_CAMARA = 500  # eventos por cámara que devuelve /api/eventos
TIMEOUT_BORRAR = 120    # s para borrar un clip

# Claves que el panel puede leer y modificar (nunca credenciales).
ESCALARES = ("MOTION_THRESHOLD", "MOTION_CONFIRM", "MOTION_END_SECONDS",
             "PRE_ROLL", "POST_ROLL")

CABECERAS_SEGURIDAD = {
    "Content-Security-Policy": ("default-src 'self'; img-src 'self' blob: data:; "
                                "media-src 'self'; style-src 'self'; script-src 'self'; "
                                "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}


# ---------------------------------------------------------------------------
# Token de acceso
# ---------------------------------------------------------------------------

def ruta_token(config):
    return os.path.join(os.path.dirname(os.path.expanduser(config)), "panel.token")


def obtener_token(ruta):
    """Lee el token o lo crea (permisos 600)."""
    try:
        with open(ruta, encoding="utf-8") as f:
            token = f.read().strip()
        if len(token) >= 32:
            os.chmod(ruta, 0o600)
            return token
    except FileNotFoundError:
        pass
    token = secrets.token_urlsafe(32)
    os.makedirs(os.path.dirname(ruta), mode=0o700, exist_ok=True)
    fd = os.open(ruta, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, (token + "\n").encode())
    finally:
        os.close(fd)
    return token


# ---------------------------------------------------------------------------
# Edición segura del config
# ---------------------------------------------------------------------------

def _escapar(valor):
    return valor.replace("\\", "\\\\").replace('"', '\\"')


def bloque_lista(clave, elementos):
    if not elementos:
        return f"{clave}=(\n)\n"
    return f"{clave}=(\n" + "".join(f'    "{_escapar(e)}"\n' for e in elementos) + ")\n"


def reemplazar_clave(texto, clave, valor=None, lista=None):
    """Cambia el valor de `clave` en el texto del config conservando el resto.

    Con `valor` (entero) cambia una línea simple y mantiene su comentario final.
    Con `lista` reescribe el arreglo completo. Si la clave no existe, se añade.
    """
    lineas = texto.splitlines(keepends=True)
    patron = re.compile(rf"^(\s*{clave}=)(.*)$")
    for i, linea in enumerate(lineas):
        m = patron.match(linea.rstrip("\n"))
        if not m:
            continue
        resto = m.group(2).lstrip()
        if lista is not None:
            fin = i
            if resto.startswith("("):
                _, cerrado = mr._escanear(resto[1:], i + 1)
                while not cerrado:
                    fin += 1
                    if fin >= len(lineas):
                        raise mr.ConfigError(f"falta ')' al final de {clave}")
                    _, cerrado = mr._escanear(lineas[fin], fin + 1)
            lineas[i:fin + 1] = [bloque_lista(clave, lista)]
        else:
            comentario = re.search(r"(\s+#.*)$", m.group(2))
            lineas[i] = (f"{m.group(1)}{int(valor)}"
                         f"{comentario.group(1) if comentario else ''}\n")
        return "".join(lineas)
    extra = bloque_lista(clave, lista) if lista is not None else f"{clave}={int(valor)}\n"
    if texto and not texto.endswith("\n"):
        texto += "\n"
    return texto + extra


def aplicar_cambios(texto, cambios, camaras):
    """Aplica los cambios del panel al texto del config. Devuelve el texto nuevo.

    Valida tipos y cámaras; el resultado se valida además con el parser real.
    """
    nuevo = texto
    for clave in ESCALARES:
        if clave in cambios:
            v = cambios[clave]
            if not isinstance(v, int) or isinstance(v, bool):
                raise mr.ConfigError(f"{clave} debe ser un número entero")
            nuevo = reemplazar_clave(nuevo, clave, valor=v)
    if "ENCRYPT_CLIPS" in cambios:
        v = cambios["ENCRYPT_CLIPS"]
        if v not in (0, 1) or isinstance(v, bool):
            raise mr.ConfigError("ENCRYPT_CLIPS debe ser 0 o 1")
        nuevo = reemplazar_clave(nuevo, "ENCRYPT_CLIPS", valor=v)
    if "umbrales" in cambios:
        u = cambios["umbrales"]
        if not isinstance(u, dict):
            raise mr.ConfigError("umbrales debe ser un objeto")
        elementos = []
        for cam, n in sorted(u.items()):
            if cam not in camaras:
                raise mr.ConfigError(f"cámara desconocida {cam!r}")
            if not isinstance(n, int) or isinstance(n, bool):
                raise mr.ConfigError(f"el umbral de {cam!r} debe ser un entero")
            elementos.append(f"{cam}|{n}")
        nuevo = reemplazar_clave(nuevo, "MOTION_THRESHOLDS", lista=elementos)
    if "mascaras" in cambios:
        z = cambios["mascaras"]
        if not isinstance(z, dict):
            raise mr.ConfigError("mascaras debe ser un objeto")
        elementos = []
        for cam, zonas in sorted(z.items()):
            if cam not in camaras:
                raise mr.ConfigError(f"cámara desconocida {cam!r}")
            if not isinstance(zonas, list):
                raise mr.ConfigError("las zonas deben ser una lista")
            for zona in zonas:
                if (not isinstance(zona, list) or len(zona) != 4
                        or not all(isinstance(n, int) and not isinstance(n, bool) for n in zona)):
                    raise mr.ConfigError("cada zona debe ser [x, y, ancho, alto] en enteros")
                elementos.append(f"{cam}|{','.join(str(n) for n in zona)}")
        nuevo = reemplazar_clave(nuevo, "MOTION_MASKS", lista=elementos)
    return nuevo


def guardar_config(ruta, cambios):
    """Valida y escribe el config de forma atómica, con permisos 600."""
    ruta = os.path.expanduser(ruta)
    with open(ruta, encoding="utf-8") as f:
        texto = f.read()
    actual = mr.validar_config(mr.parsear_config(texto))
    nuevo = aplicar_cambios(texto, cambios, actual["CAMERAS"])
    validado = mr.validar_config(mr.parsear_config(nuevo))
    # Nada fuera de lo editable puede cambiar (credenciales, cámaras, destino...).
    antes, despues = mr.parsear_config(texto), mr.parsear_config(nuevo)
    editables = set(ESCALARES) | {"MOTION_THRESHOLDS", "MOTION_MASKS", "ENCRYPT_CLIPS"}
    for clave in set(antes) | set(despues):
        if clave not in editables and antes.get(clave) != despues.get(clave):
            raise mr.ConfigError(f"el panel no puede modificar {clave}")
    tmp = ruta + ".panel.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, nuevo.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, ruta)
    return validado


def config_publica(cfg):
    """Lo que el panel puede mostrar del config. Sin credenciales."""
    return {
        "camaras": list(cfg["CAMERAS"]),
        **{c: cfg[c] for c in ESCALARES},
        "umbrales": cfg["UMBRALES"],
        "mascaras": {c: [list(z) for z in zs] for c, zs in cfg["MASCARAS"].items()},
        "retencion_dias": cfg["RETENTION_DAYS"],
        "cifrado": {"disponible": bool(cfg["RCLONE_CRYPT_REMOTE"]),
                    "activo": bool(cfg["ENCRYPT_CLIPS"])},
    }


# ---------------------------------------------------------------------------
# Datos para las vistas
# ---------------------------------------------------------------------------

PATRON_FIN = re.compile(r"^\[(?P<cam>[^\]]+)\] movimiento FIN \S+ \(duración (?P<dur>\d+) s, "
                        r"nivel máximo (?P<max>\d+)‰, umbral (?P<umbral>\d+)‰\)")
PATRON_CLIP = re.compile(r"^\[(?P<cam>[^\]]+)\] clip guardado: \S*/(?P<nombre>[^/\s]+\.mp4) ")


def leer_eventos(horas=24, journal=None):
    """Eventos de movimiento de las últimas `horas` (del journal del servicio)."""
    if journal is None:
        try:
            r = subprocess.run(["journalctl", "--user", "-u", SERVICIO, "--since",
                                f"-{int(horas)}h", "-o", "json", "--no-pager",
                                "--output-fields=MESSAGE"],
                               capture_output=True, text=True, timeout=20)
            journal = r.stdout
        except (OSError, subprocess.SubprocessError):
            return []
    eventos = []
    for linea in journal.splitlines():
        try:
            e = json.loads(linea)
        except ValueError:
            continue
        msg = e.get("MESSAGE")
        if not isinstance(msg, str):
            continue
        t = int(e.get("__REALTIME_TIMESTAMP", 0)) / 1e6
        m = PATRON_FIN.match(msg)
        if m:
            eventos.append({"t": t, "camara": m["cam"], "duracion": int(m["dur"]),
                            "nivel_max": int(m["max"]), "umbral": int(m["umbral"]),
                            "clip": None})
            continue
        m = PATRON_CLIP.match(msg)
        if m:
            for ev in reversed(eventos):
                if ev["camara"] == m["cam"] and ev["clip"] is None:
                    ev["clip"] = m["nombre"]
                    break
    # Tope por cámara (no global): una cámara ruidosa no recorta a las demás.
    cuenta, recorte = {}, []
    for ev in reversed(eventos):
        n = cuenta.get(ev["camara"], 0)
        if n < MAX_EVENTOS_CAMARA:
            cuenta[ev["camara"]] = n + 1
            recorte.append(ev)
    return recorte[::-1]


def estado_servicio():
    try:
        r = subprocess.run(["systemctl", "--user", "is-active", SERVICIO],
                           capture_output=True, text=True, timeout=10)
        return r.stdout.strip() or "desconocido"
    except (OSError, subprocess.SubprocessError):
        return "desconocido"


def imagen_camara(titulo):
    """JPEG del segmento más reciente ya cerrado del buffer (sin abrir la cámara)."""
    carpeta = mr.carpeta_buffer(titulo)
    segmentos = mr.listar_segmentos(carpeta)
    if len(segmentos) < 2:
        return None
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
                        "-i", segmentos[-2], "-frames:v", "1", "-vf", "scale=640:-2",
                        "-q:v", "5", "-f", "image2", "-c:v", "mjpeg", "pipe:1"],
                       capture_output=True, timeout=20)
    return r.stdout if r.returncode == 0 and r.stdout else None


class Panel:
    """Estado compartido del servidor: config, token y cachés."""

    def __init__(self, config, rclone="rclone"):
        self.config = config
        self.rclone = rclone
        self.token = obtener_token(ruta_token(config))
        self._lock = threading.Lock()
        self._clips = (0.0, None)
        self._imagenes = {}

    def cfg(self):
        return mr.cargar_config(self.config)

    def clips(self, forzar=False):
        with self._lock:
            t, datos = self._clips
            if datos is not None and not forzar and time.time() - t < CACHE_CLIPS:
                return datos
        cfg = self.cfg()
        ahora, dias = time.time(), cfg["RETENTION_DAYS"]
        lista, errores = [], []
        for d in mr.destinos(cfg):
            try:
                archivos = mr.listar_remoto(d["remoto"], self.rclone)
            except mr.ErrorRclone as e:
                # Si falla uno, se muestran los del otro y se informa del fallo.
                errores.append(f"{'cifrados' if d['cifrado'] else 'sin cifrar'}: {e}")
                continue
            for a in archivos:
                m = mr.PATRON_CLIP.match(os.path.basename(a["ruta"]))
                if not m:
                    continue
                f, h = m.group("fecha"), m.group("hora")
                lista.append({
                    "ruta": a["ruta"], "destino": d["nombre"], "cifrado": d["cifrado"],
                    "camara": m.group("cam"),
                    "fecha": f"{f[:4]}-{f[4:6]}-{f[6:]}", "hora": f"{h[:2]}:{h[2:4]}:{h[4:]}",
                    "bytes": a["bytes"], "mtime": a["mtime"],
                    "vence_en_h": round((a["mtime"] + dias * 86400 - ahora) / 3600, 1)})
        if errores and not lista and len(errores) == len(mr.destinos(cfg)):
            raise mr.ErrorRclone("red", "; ".join(errores))
        lista.sort(key=lambda c: (c["fecha"], c["hora"]), reverse=True)
        datos = {"clips": lista, "total_bytes": sum(c["bytes"] for c in lista),
                 "retencion_dias": dias, "actualizado": ahora, "errores": errores}
        with self._lock:
            self._clips = (time.time(), datos)
        return datos

    def tamano_clip(self, ruta, destino="normal"):
        """Tamaño del clip si está en el listado de ese destino; si no, None."""
        for intento in (False, True):
            for c in self.clips(forzar=intento)["clips"]:
                if c["ruta"] == ruta and c["destino"] == destino:
                    return c["bytes"]
        return None

    def remoto_de(self, destino):
        for d in mr.destinos(self.cfg()):
            if d["nombre"] == destino:
                return d["remoto"]
        return None

    def borrar_clip(self, ruta, destino="normal"):
        """Manda a la papelera de Drive un clip del listado.

        Devuelve True si lo borró y False si no está en Drive (ya se borró o la
        ruta no es un clip). Solo acepta rutas del listado de `clips()` y usa
        `rclone deletefile`, que no interpreta comodines. No borra carpetas: la
        retención diaria quita las vacías, así no se pisa con una subida en curso.
        """
        base = self.remoto_de(destino)
        if base is None or self.tamano_clip(ruta, destino) is None:
            return False
        remoto = base.rstrip("/") + "/" + ruta
        r = subprocess.run([self.rclone, "deletefile", remoto, "--drive-use-trash=true",
                            "--ask-password=false"],
                           capture_output=True, text=True, timeout=TIMEOUT_BORRAR,
                           stdin=subprocess.DEVNULL)
        if r.returncode not in (0, 4):           # 4 = el archivo ya no existe
            ultima = (r.stderr.strip().splitlines() or ["sin detalle"])[-1][:200]
            raise mr.ErrorRclone(mr.clasificar_error_rclone(r.stderr), ultima)
        with self._lock:                          # quitarlo del listado en caché
            t, datos = self._clips
            if datos is not None:
                quedan = [c for c in datos["clips"]
                          if not (c["ruta"] == ruta and c["destino"] == destino)]
                datos = dict(datos, clips=quedan, total_bytes=sum(c["bytes"] for c in quedan))
                self._clips = (t, datos)
        if r.returncode == 4:
            return False
        print(f"[panel] clip enviado a la papelera de Drive: {os.path.basename(ruta)}",
              file=sys.stderr, flush=True)
        return True

    def imagen(self, titulo):
        with self._lock:
            t, datos = self._imagenes.get(titulo, (0.0, None))
            if datos is not None and time.time() - t < CACHE_IMAGEN:
                return datos
        datos = imagen_camara(titulo)
        with self._lock:
            self._imagenes[titulo] = (time.time(), datos)
        return datos


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def rango_pedido(cabecera, tamano):
    """Interpreta 'bytes=a-b'. Devuelve (inicio, fin) inclusivo, o None si no aplica.

    Lanza ValueError si el rango es inválido o no satisfacible.
    """
    if not cabecera:
        return None
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", cabecera.strip())
    if not m or (not m.group(1) and not m.group(2)):
        raise ValueError("rango inválido")
    if not m.group(1):                       # sufijo: últimos N bytes
        n = int(m.group(2))
        if n == 0:
            raise ValueError("rango vacío")
        return max(0, tamano - n), tamano - 1
    inicio = int(m.group(1))
    fin = int(m.group(2)) if m.group(2) else tamano - 1
    if inicio >= tamano or fin < inicio:
        raise ValueError("rango no satisfacible")
    return inicio, min(fin, tamano - 1)


class Manejador(BaseHTTPRequestHandler):
    server_version = "motion-recorder-panel"
    sys_version = ""
    panel = None  # se asigna al crear el servidor

    # --- utilidades ---
    def log_message(self, formato, *args):
        # Sin la query (puede llevar el token en la primera visita).
        print(f"[panel] {self.command} {urlsplit(self.path).path} -> "
              f"{args[1] if len(args) > 1 else ''}", file=sys.stderr, flush=True)

    def _cabeceras(self, codigo, tipo, largo=None, extra=None):
        self.send_response(codigo)
        self.send_header("Content-Type", tipo)
        if largo is not None:
            self.send_header("Content-Length", str(largo))
        for k, v in CABECERAS_SEGURIDAD.items():
            self.send_header(k, v)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def _json(self, datos, codigo=200):
        cuerpo = json.dumps(datos, ensure_ascii=False).encode("utf-8")
        self._cabeceras(codigo, "application/json; charset=utf-8", len(cuerpo))
        self.wfile.write(cuerpo)

    def _error(self, codigo, mensaje):
        self._json({"error": mensaje}, codigo)

    def _host_valido(self):
        puerto = self.server.server_address[1]
        return self.headers.get("Host", "") in (f"127.0.0.1:{puerto}", f"localhost:{puerto}")

    def _cookie_valida(self):
        c = http.cookies.SimpleCookie()
        try:
            c.load(self.headers.get("Cookie", ""))
        except http.cookies.CookieError:
            return False
        valor = c[COOKIE].value if COOKIE in c else ""
        return hmac.compare_digest(valor.encode(), self.panel.token.encode())

    def _autorizado(self):
        if not self._host_valido():
            self._error(421, "host no permitido")
            return False
        if not self._cookie_valida():
            self._cabeceras(401, "text/plain; charset=utf-8")
            self.wfile.write("Sin acceso. Abre el panel con la URL de "
                             "`./panel.py --url`.\n".encode("utf-8"))
            return False
        return True

    # --- GET ---
    def do_GET(self):
        url = urlsplit(self.path)
        q = parse_qs(url.query)
        if not self._host_valido():
            return self._error(421, "host no permitido")
        if url.path == "/" and "token" in q:
            if hmac.compare_digest(q["token"][0].encode(), self.panel.token.encode()):
                return self._cabeceras(303, "text/plain", 0, {
                    "Location": "/",
                    "Set-Cookie": (f"{COOKIE}={self.panel.token}; HttpOnly; "
                                   "SameSite=Strict; Path=/; Max-Age=2592000")})
            return self._error(401, "token incorrecto")
        if not self._autorizado():
            return
        try:
            if url.path == "/":
                return self._estatico("index.html")
            if url.path.startswith("/static/"):
                return self._estatico(url.path[len("/static/"):])
            if url.path == "/api/config":
                return self._json(config_publica(self.panel.cfg()))
            if url.path == "/api/estado":
                return self._api_estado()
            if url.path == "/api/eventos":
                horas = min(max(int(q.get("horas", ["24"])[0]), 1), 168)
                return self._json({"eventos": leer_eventos(horas)})
            if url.path.startswith("/api/imagen/"):
                return self._api_imagen(url.path[len("/api/imagen/"):])
            if url.path == "/api/clips":
                return self._json(self.panel.clips(forzar="actualizar" in q))
            if url.path == "/api/video":
                return self._api_video(q.get("ruta", [""])[0], q.get("destino", ["normal"])[0],
                                       "descargar" in q)
        except mr.ConfigError as e:
            return self._error(500, f"configuración: {e}")
        except mr.ErrorRclone as e:
            return self._error(502, f"rclone: {e}")
        except ValueError:
            return self._error(400, "parámetro inválido")
        except subprocess.TimeoutExpired:
            return self._error(504, "tiempo de espera agotado")
        except (OSError, subprocess.SubprocessError) as e:
            return self._error(500, f"error interno: {e.__class__.__name__}")
        self._error(404, "no encontrado")

    def _estatico(self, nombre):
        if nombre not in ESTATICOS:
            return self._error(404, "no encontrado")
        with open(os.path.join(WEB, nombre), "rb") as f:
            datos = f.read()
        tipo = mimetypes.guess_type(nombre)[0] or "application/octet-stream"
        if tipo.startswith("text/") or tipo.endswith("javascript"):
            tipo += "; charset=utf-8"
        self._cabeceras(200, tipo, len(datos))
        self.wfile.write(datos)

    def _api_estado(self):
        cfg = self.panel.cfg()
        camaras = {}
        for titulo in cfg["CAMERAS"]:
            e = mr.leer_estado_camara(titulo)
            if e is not None:
                e["edad"] = round(time.time() - e.get("t", 0), 1)
            camaras[titulo] = e
        self._json({"servicio": estado_servicio(), "camaras": camaras})

    def _api_imagen(self, titulo):
        from urllib.parse import unquote
        titulo = unquote(titulo)
        if titulo not in self.panel.cfg()["CAMERAS"]:
            return self._error(404, "cámara desconocida")
        datos = self.panel.imagen(titulo)
        if not datos:
            return self._error(503, "sin imagen todavía (¿servicio parado?)")
        self._cabeceras(200, "image/jpeg", len(datos))
        self.wfile.write(datos)

    def _api_video(self, ruta, destino, descargar):
        tamano = self.panel.tamano_clip(ruta, destino)
        if tamano is None:
            return self._error(404, "clip no encontrado")
        try:
            rango = rango_pedido(self.headers.get("Range"), tamano)
        except ValueError:
            return self._cabeceras(416, "text/plain", 0,
                                   {"Content-Range": f"bytes */{tamano}"})
        inicio, fin = rango if rango else (0, tamano - 1)
        extra = {"Accept-Ranges": "bytes"}
        if rango:
            extra["Content-Range"] = f"bytes {inicio}-{fin}/{tamano}"
        if descargar:
            nombre = os.path.basename(ruta)
            extra["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(nombre)}"
        remoto = self.panel.remoto_de(destino).rstrip("/") + "/" + ruta
        proc = subprocess.Popen(
            [self.panel.rclone, "cat", remoto, "--offset", str(inicio),
             "--count", str(fin - inicio + 1), "--ask-password=false"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            self._cabeceras(206 if rango else 200, "video/mp4", fin - inicio + 1, extra)
            while True:
                trozo = proc.stdout.read(256 * 1024)
                if not trozo:
                    break
                self.wfile.write(trozo)
        except (BrokenPipeError, ConnectionResetError):
            pass  # el navegador cortó (salto en el video): normal
        finally:
            proc.kill()
            proc.wait()
            proc.stdout.close()

    # --- POST ---
    def do_POST(self):
        url = urlsplit(self.path)
        if not self._autorizado():
            return
        # Contra peticiones cruzadas: cabecera propia (obliga a preflight CORS)
        # y Origin, si viene, de este mismo panel.
        origen = self.headers.get("Origin")
        if self.headers.get("X-Panel") != "1" or (
                origen and urlsplit(origen).netloc != self.headers.get("Host")):
            return self._error(403, "petición rechazada")
        try:
            largo = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self._error(400, "Content-Length inválido")
        if largo > MAX_CUERPO:
            return self._error(413, "petición demasiado grande")
        cuerpo = self.rfile.read(largo) if largo else b"{}"
        try:
            datos = json.loads(cuerpo or b"{}")
        except ValueError:
            return self._error(400, "JSON inválido")
        if url.path == "/api/config":
            if not isinstance(datos, dict):
                return self._error(400, "se esperaba un objeto")
            try:
                cfg = guardar_config(self.panel.config, datos)
            except mr.ConfigError as e:
                return self._error(400, str(e))
            return self._json({"ok": True, "config": config_publica(cfg)})
        if url.path == "/api/clips/borrar":
            ruta = datos.get("ruta") if isinstance(datos, dict) else None
            destino = datos.get("destino", "normal") if isinstance(datos, dict) else None
            if not isinstance(ruta, str) or not ruta or not isinstance(destino, str):
                return self._error(400, "se esperaba la ruta de un clip")
            try:
                borrado = self.panel.borrar_clip(ruta, destino)
            except mr.ErrorRclone as e:
                return self._error(502, f"rclone: {e}")
            except subprocess.TimeoutExpired:
                return self._error(504, "Drive tardó demasiado en responder")
            except (mr.ConfigError, OSError, subprocess.SubprocessError) as e:
                return self._error(500, f"no se pudo eliminar: {e}")
            if not borrado:
                return self._error(404, "el clip ya no está en Drive")
            return self._json({"ok": True, "ruta": ruta})
        if url.path == "/api/reiniciar":
            try:
                r = subprocess.run(["systemctl", "--user", "restart", SERVICIO],
                                   capture_output=True, text=True, timeout=60)
            except (OSError, subprocess.SubprocessError) as e:
                return self._error(500, f"no se pudo reiniciar: {e}")
            if r.returncode != 0:
                return self._error(500, "systemctl devolvió un error")
            return self._json({"ok": True, "servicio": estado_servicio()})
        self._error(404, "no encontrado")


def crear_servidor(panel, puerto):
    clase = type("ManejadorPanel", (Manejador,), {"panel": panel})
    servidor = ThreadingHTTPServer(("127.0.0.1", puerto), clase)
    servidor.daemon_threads = True
    return servidor


def main(argv=None):
    p = argparse.ArgumentParser(prog="panel.py", description=__doc__.splitlines()[0])
    p.add_argument("--config", default=mr.CONFIG_POR_DEFECTO)
    p.add_argument("--port", type=int, help="puerto (por defecto PANEL_PORT)")
    p.add_argument("--url", action="store_true", help="imprimir la URL de acceso y salir")
    args = p.parse_args(argv)
    try:
        cfg = mr.cargar_config(args.config)
    except mr.ConfigError as e:
        print(f"panel: error: {e}", file=sys.stderr)
        return 1
    puerto = args.port or cfg["PANEL_PORT"]
    panel = Panel(args.config)
    if args.url:
        print(f"http://127.0.0.1:{puerto}/?token={panel.token}")
        return 0
    try:
        servidor = crear_servidor(panel, puerto)
    except OSError as e:
        print(f"panel: no se pudo escuchar en 127.0.0.1:{puerto}: {e.strerror}",
              file=sys.stderr)
        return 1
    print(f"[panel] escuchando en http://127.0.0.1:{puerto}/ "
          "(abre la URL de `./panel.py --url`)", file=sys.stderr, flush=True)
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        servidor.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
