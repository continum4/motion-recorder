#!/usr/bin/env python3
"""motion-recorder: graba clips cuando una cámara Tapo detecta movimiento.

Task 1: configuración, validación y comprobación (--check).
Task 2: buffer circular de segmentos de la cámara (stream principal).
Task 3: detector de movimiento sobre el stream de baja resolución.
Task 4: armado de clips (pre-roll + evento + post-roll) a partir del buffer.
Task 5: cola local y subida a Google Drive con rclone.
Task 6: retención en Drive, tope de la cola local y estado del almacenamiento.
Task 7: notificaciones opcionales (clip subido, ausencia de clips) y servicio systemd.
Solo biblioteca estándar; ffmpeg y rclone son programas externos.
"""

import argparse
import datetime
import io
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from collections import deque
from urllib.parse import quote

CONFIG_POR_DEFECTO = "~/.config/motion-recorder/recorder.conf"
DEPENDENCIAS = ("ffmpeg", "rclone")

# clave: (tipo, valor por defecto). El valor por defecto None = obligatoria.
ESQUEMA = {
    "CAM_USER": (str, None),
    "CAM_PASS": (str, None),
    "CAM_PORT": (int, 554),
    "CAMERAS": (list, None),
    "STREAM_MAIN": (str, "stream1"),
    "STREAM_DETECT": (str, "stream2"),
    "MOTION_THRESHOLD": (int, 8),
    "MOTION_CONFIRM": (int, 3),
    "MOTION_END_SECONDS": (int, 5),
    "MOTION_THRESHOLDS": (list, []),
    "MOTION_MASKS": (list, []),
    "PRE_ROLL": (int, 10),
    "POST_ROLL": (int, 15),
    "MAX_CLIP_SECONDS": (int, 120),
    "SEGMENT_SECONDS": (int, 10),
    "BUFFER_SECONDS": (int, 180),
    "CLIPS_DIR": (str, "~/.local/share/motion-recorder/clips"),
    "RCLONE_REMOTE": (str, "gdrive:MotionRecorder"),
    "RCLONE_CRYPT_REMOTE": (str, ""),
    "ENCRYPT_CLIPS": (int, 0),
    "RETENTION_DAYS": (int, 7),
    "LOCAL_QUEUE_MAX_MB": (int, 2048),
    "NOTIFY_UPLOAD": (int, 0),
    "NO_CLIPS_ALERT_HOURS": (int, 0),
    "BLACK_ALERT_MINUTES": (int, 10),
    "PANEL_PORT": (int, 8790),
}


# Claves de texto que pueden quedar vacías (función opcional desactivada).
PUEDEN_ESTAR_VACIAS = {"RCLONE_CRYPT_REMOTE"}


class ConfigError(Exception):
    """Error de configuración o de entorno, con mensaje apto para el usuario."""


# ---------------------------------------------------------------------------
# Avisos
# ---------------------------------------------------------------------------

def avisar(mensaje, titulo="motion-recorder"):
    """Escribe en stderr y, si no hay terminal (servicio), usa notify-send."""
    print(f"{titulo}: {mensaje}", file=sys.stderr)
    if not sys.stderr.isatty() and shutil.which("notify-send"):
        try:
            subprocess.run(
                ["notify-send", "-a", "motion-recorder", titulo, mensaje],
                timeout=5, check=False,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError):
            pass


# ---------------------------------------------------------------------------
# Parser seguro del config (subconjunto de bash, sin ejecutar nada)
# ---------------------------------------------------------------------------

def _escanear(texto, linea):
    """Divide `texto` en palabras. Devuelve (palabras, cerrado).

    Soporta comillas dobles (con \\" y \\\\), comillas simples (literales),
    palabras sin comillas y comentarios con '#'. `cerrado` es True si se
    encontró un ')' fuera de comillas. No hay expansión de variables ni de
    comandos: todo el contenido se toma literalmente.
    """
    palabras = []
    i, n = 0, len(texto)
    while i < n:
        c = texto[i]
        if c.isspace():
            i += 1
        elif c == "#":
            break
        elif c == ")":
            resto = texto[i + 1:].strip()
            if resto and not resto.startswith("#"):
                raise ConfigError(f"línea {linea}: texto inesperado tras ')'")
            return palabras, True
        elif c == "(":
            raise ConfigError(f"línea {linea}: paréntesis inesperado")
        else:
            palabra = []
            while i < n and not texto[i].isspace() and texto[i] not in "#()":
                c = texto[i]
                if c == '"':
                    i += 1
                    while True:
                        if i >= n:
                            raise ConfigError(f"línea {linea}: comillas sin cerrar")
                        c = texto[i]
                        if c == "\\" and i + 1 < n and texto[i + 1] in '"\\':
                            palabra.append(texto[i + 1])
                            i += 2
                        elif c == '"':
                            i += 1
                            break
                        else:
                            palabra.append(c)
                            i += 1
                elif c == "'":
                    fin = texto.find("'", i + 1)
                    if fin < 0:
                        raise ConfigError(f"línea {linea}: comillas sin cerrar")
                    palabra.append(texto[i + 1:fin])
                    i = fin + 1
                else:
                    palabra.append(c)
                    i += 1
            palabras.append("".join(palabra))
    return palabras, False


def parsear_config(texto):
    """Convierte el texto del config en un dict {clave: str | list[str]}."""
    valores = {}
    lineas = texto.splitlines()
    i = 0
    while i < len(lineas):
        num = i + 1
        linea = lineas[i].strip()
        i += 1
        if not linea or linea.startswith("#"):
            continue
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", linea)
        if not m:
            raise ConfigError(f"línea {num}: se esperaba CLAVE=valor")
        clave, resto = m.group(1), m.group(2).lstrip()
        if clave in valores:
            raise ConfigError(f"línea {num}: {clave} está repetida")
        if resto.startswith("("):
            elementos, cerrado = _escanear(resto[1:], num)
            while not cerrado:
                if i >= len(lineas):
                    raise ConfigError(f"línea {num}: falta ')' al final de {clave}")
                mas, cerrado = _escanear(lineas[i], i + 1)
                elementos += mas
                i += 1
            valores[clave] = elementos
        else:
            palabras, cerrado = _escanear(resto, num)
            if cerrado or len(palabras) > 1:
                raise ConfigError(
                    f"línea {num}: el valor de {clave} debe ser una sola "
                    "palabra (usa comillas si tiene espacios)")
            valores[clave] = palabras[0] if palabras else ""
    return valores


def validar_config(crudo):
    """Aplica el esquema: tipos, valores por defecto y cámaras."""
    for clave in crudo:
        if clave not in ESQUEMA:
            print(f"motion-recorder: aviso: clave desconocida {clave}",
                  file=sys.stderr)
    cfg = {}
    for clave, (tipo, defecto) in ESQUEMA.items():
        if clave not in crudo:
            if defecto is None:
                raise ConfigError(f"falta la clave obligatoria {clave}")
            cfg[clave] = list(defecto) if isinstance(defecto, list) else defecto
            continue
        valor = crudo[clave]
        if tipo is list:
            if not isinstance(valor, list):
                raise ConfigError(f"{clave} debe ser un arreglo: ( \"...\" )")
        elif isinstance(valor, list):
            raise ConfigError(f"{clave} debe ser un valor simple, no un arreglo")
        elif tipo is int:
            try:
                valor = int(valor)
            except ValueError:
                raise ConfigError(f"{clave} debe ser un número entero") from None
            if valor < 0:
                raise ConfigError(f"{clave} no puede ser negativo")
        elif not valor and clave not in PUEDEN_ESTAR_VACIAS:
            raise ConfigError(f"{clave} no puede estar vacía")
        cfg[clave] = valor

    if not 1 <= cfg["CAM_PORT"] <= 65535:
        raise ConfigError("CAM_PORT debe estar entre 1 y 65535")
    for clave in ("MOTION_THRESHOLD", "MOTION_CONFIRM", "MOTION_END_SECONDS"):
        if cfg[clave] < 1:
            raise ConfigError(f"{clave} debe ser al menos 1")
    if not 1024 <= cfg["PANEL_PORT"] <= 65535:
        raise ConfigError("PANEL_PORT debe estar entre 1024 y 65535")
    if cfg["NOTIFY_UPLOAD"] not in (0, 1):
        raise ConfigError("NOTIFY_UPLOAD debe ser 0 o 1")
    if cfg["RETENTION_DAYS"] < 1:
        raise ConfigError("RETENTION_DAYS debe ser al menos 1")
    if cfg["LOCAL_QUEUE_MAX_MB"] < 50:
        raise ConfigError("LOCAL_QUEUE_MAX_MB debe ser al menos 50 (cabe un clip largo)")
    if cfg["SEGMENT_SECONDS"] < 2:
        raise ConfigError("SEGMENT_SECONDS debe ser al menos 2")
    if cfg["MAX_CLIP_SECONDS"] <= cfg["PRE_ROLL"] + cfg["POST_ROLL"]:
        raise ConfigError("MAX_CLIP_SECONDS debe ser mayor que PRE_ROLL + POST_ROLL")
    # Un clip largo se arma cuando ya pasó su duración máxima más la espera de
    # cierre de segmentos: el buffer debe seguir conservando su inicio.
    minimo = cfg["MAX_CLIP_SECONDS"] + 3 * cfg["SEGMENT_SECONDS"]
    if cfg["BUFFER_SECONDS"] < minimo:
        raise ConfigError(
            f"BUFFER_SECONDS debe ser al menos MAX_CLIP_SECONDS + 3 segmentos ({minimo})")
    validar_remoto(cfg["RCLONE_REMOTE"])
    if cfg["ENCRYPT_CLIPS"] not in (0, 1):
        raise ConfigError("ENCRYPT_CLIPS debe ser 0 o 1")
    cifrado = cfg["RCLONE_CRYPT_REMOTE"]
    if cifrado:
        validar_remoto(cifrado)
        if cifrado.rstrip("/") == cfg["RCLONE_REMOTE"].rstrip("/"):
            raise ConfigError("RCLONE_CRYPT_REMOTE debe ser distinto de RCLONE_REMOTE")
    elif cfg["ENCRYPT_CLIPS"]:
        raise ConfigError("ENCRYPT_CLIPS=1 necesita RCLONE_CRYPT_REMOTE "
                          '(por ejemplo "motioncrypt:TapoCameras")')
    cfg["DESTINOS"] = [{"nombre": "normal", "remoto": cfg["RCLONE_REMOTE"], "cifrado": False}]
    if cifrado:
        cfg["DESTINOS"].append({"nombre": "cifrado", "remoto": cifrado, "cifrado": True})
    cfg["DESTINO_SUBIDA"] = cifrado if cfg["ENCRYPT_CLIPS"] else cfg["RCLONE_REMOTE"]
    cfg["CAMERAS"] = _parsear_camaras(cfg["CAMERAS"])
    cfg["UMBRALES"] = _parsear_umbrales(cfg["MOTION_THRESHOLDS"], cfg["CAMERAS"])
    cfg["MASCARAS"] = _parsear_mascaras(cfg["MOTION_MASKS"], cfg["CAMERAS"])
    return cfg


def destinos(cfg):
    """Destinos de Drive con clips: el normal y, si está configurado, el cifrado.

    Los dos se listan, se muestran y se limpian siempre, aunque los clips nuevos
    solo vayan a uno: así se puede activar o desactivar el cifrado sin perder
    acceso a lo ya subido.
    """
    return cfg.get("DESTINOS") or [
        {"nombre": "normal", "remoto": cfg["RCLONE_REMOTE"], "cifrado": False}]


def tipo_remoto(remoto, rclone="rclone"):
    """Tipo de backend del remoto ("drive", "crypt"...) o None si no existe."""
    if remoto.startswith("/"):
        return "local"
    nombre = remoto.partition(":")[0]
    r = subprocess.run([rclone, "listremotes", "--long", "--ask-password=false"],
                       capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    for linea in r.stdout.splitlines():
        partes = linea.split()
        if len(partes) >= 2 and partes[0] == nombre + ":":
            return partes[1]
    return None


def validar_remoto(remoto):
    """Exige una carpeta concreta: el borrado por antigüedad nunca debe poder
    apuntar a la raíz de un Drive ni a un directorio amplio."""
    if remoto.startswith("/"):
        partes = [p for p in remoto.split("/") if p]
        if len(partes) < 2:
            raise ConfigError("RCLONE_REMOTE local debe ser una carpeta dedicada "
                              "(al menos dos niveles, p. ej. /var/clips/motion)")
        ruta = remoto
    else:
        nombre, sep, ruta = remoto.partition(":")
        if not sep or not nombre:
            raise ConfigError('RCLONE_REMOTE debe tener la forma "remoto:carpeta"')
        if not ruta.strip("/"):
            raise ConfigError("RCLONE_REMOTE debe incluir una carpeta (por ejemplo "
                              f'"{nombre}:MotionRecorder"), no la raíz del remoto')
    if ".." in ruta.split("/"):
        raise ConfigError("RCLONE_REMOTE no puede contener '..'")


def _camara_y_valor(elem, clave, camaras):
    titulo, sep, valor = (p.strip() for p in elem.partition("|"))
    if not sep or not titulo or not valor:
        raise ConfigError(f'{clave}: elemento inválido {elem!r}')
    if titulo not in camaras:
        raise ConfigError(f"{clave}: la cámara {titulo!r} no está en CAMERAS")
    return titulo, valor


def _parsear_umbrales(elementos, camaras):
    """MOTION_THRESHOLDS=("Cámara|N" ...): umbral propio de una cámara."""
    umbrales = {}
    for elem in elementos:
        titulo, valor = _camara_y_valor(elem, "MOTION_THRESHOLDS", camaras)
        try:
            n = int(valor)
        except ValueError:
            raise ConfigError(f"MOTION_THRESHOLDS: {valor!r} no es un entero") from None
        if not 1 <= n <= 1000:
            raise ConfigError("MOTION_THRESHOLDS: el umbral debe estar entre 1 y 1000")
        if titulo in umbrales:
            raise ConfigError(f"MOTION_THRESHOLDS: {titulo!r} está repetida")
        umbrales[titulo] = n
    return umbrales


def _parsear_mascaras(elementos, camaras):
    """MOTION_MASKS=("Cámara|x,y,ancho,alto" ...): zonas ignoradas, en % (0-100)."""
    mascaras = {}
    for elem in elementos:
        titulo, valor = _camara_y_valor(elem, "MOTION_MASKS", camaras)
        try:
            x, y, w, h = (int(v) for v in valor.split(","))
        except ValueError:
            raise ConfigError(f'MOTION_MASKS: {valor!r} debe ser "x,y,ancho,alto"') from None
        if min(x, y) < 0 or w < 1 or h < 1 or x + w > 100 or y + h > 100:
            raise ConfigError(f"MOTION_MASKS: la zona {valor!r} se sale de la imagen (0-100 %)")
        mascaras.setdefault(titulo, []).append((x, y, w, h))
    for titulo, zonas in mascaras.items():
        if not indices_analizados(zonas):
            raise ConfigError(f"MOTION_MASKS: las zonas de {titulo!r} cubren toda la imagen")
    return mascaras


def _parsear_camaras(elementos):
    camaras = {}
    for elem in elementos:
        titulo, sep, ip = (p.strip() for p in elem.partition("|"))
        if not sep or not titulo or not ip:
            raise ConfigError(f'cámara inválida {elem!r}: usa "Título|IP"')
        if titulo in camaras:
            raise ConfigError(f"la cámara {titulo!r} está repetida")
        camaras[titulo] = ip
    if not camaras:
        raise ConfigError("CAMERAS no define ninguna cámara")
    return camaras


def cargar_config(ruta):
    ruta = os.path.expanduser(ruta)
    try:
        modo = os.stat(ruta).st_mode
        with open(ruta, encoding="utf-8") as f:
            texto = f.read()
    except FileNotFoundError:
        raise ConfigError(
            f"no existe el archivo de configuración {ruta}. Copia "
            "recorder.conf.example a esa ruta y ajústalo (chmod 600)") from None
    except OSError as e:
        raise ConfigError(f"no se pudo leer {ruta}: {e.strerror}") from None
    if modo & (stat.S_IRWXG | stat.S_IRWXO):
        print(f"motion-recorder: aviso: {ruta} es legible por otros usuarios; "
              "ejecuta chmod 600", file=sys.stderr)
    try:
        return validar_config(parsear_config(texto))
    except ConfigError as e:
        raise ConfigError(f"{ruta}: {e}") from None


# ---------------------------------------------------------------------------
# URLs, dependencias y cámaras
# ---------------------------------------------------------------------------

def construir_url(cfg, ip, stream, enmascarar=False):
    """URL RTSP. Con enmascarar=True la contraseña se sustituye por ***."""
    usuario = quote(cfg["CAM_USER"], safe="")
    clave = "***" if enmascarar else quote(cfg["CAM_PASS"], safe="")
    return f"rtsp://{usuario}:{clave}@{ip}:{cfg['CAM_PORT']}/{stream}"


def seleccionar_camaras(cfg, nombre=None):
    if nombre is None:
        return dict(cfg["CAMERAS"])
    if nombre not in cfg["CAMERAS"]:
        disponibles = ", ".join(cfg["CAMERAS"])
        raise ConfigError(
            f"la cámara {nombre!r} no existe en CAMERAS (disponibles: {disponibles})")
    return {nombre: cfg["CAMERAS"][nombre]}


def faltan_dependencias():
    return [d for d in DEPENDENCIAS if shutil.which(d) is None]


def sondear_rtsp(ip, puerto, timeout=3.0):
    """Envía un RTSP OPTIONS sin credenciales. Devuelve (ok, detalle).

    OPTIONS no autentica, así que no cuenta como intento fallido y no arriesga
    el bloqueo de la cámara. Tampoco comprueba usuario ni contraseña.
    """
    peticion = (f"OPTIONS rtsp://{ip}:{puerto}/ RTSP/1.0\r\n"
                "CSeq: 1\r\n\r\n").encode()
    try:
        with socket.create_connection((ip, puerto), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(peticion)
            respuesta = s.recv(256).decode("latin-1", "replace")
    except OSError as e:
        return False, f"sin conexión ({e.strerror or e})"
    primera = respuesta.splitlines()[0] if respuesta else ""
    if primera.startswith("RTSP/1.0"):
        return True, primera
    return False, f"respuesta no RTSP: {primera[:60]!r}"


# ---------------------------------------------------------------------------
# Buffer circular de segmentos (Task 2)
# ---------------------------------------------------------------------------

EXT_SEGMENTO = ".ts"
PAUSA_AUTH = 60          # s entre reintentos tras un fallo de autenticación
MAX_FALLOS_AUTH = 3      # tras estos fallos seguidos se deja de reintentar
ESPERA_MAX = 300         # s, tope de la espera creciente
ESTABLE_TRAS = 60        # s de ejecución para considerar la conexión estable
RUIDO_FFMPEG = ("Non-monotonic DTS",)  # avisos de la cámara, muy frecuentes


def nombre_seguro(titulo):
    return re.sub(r"[^A-Za-z0-9._-]", "_", titulo) or "camara"


def carpeta_buffer(titulo):
    """Carpeta del buffer en tmpfs ($XDG_RUNTIME_DIR), una por cámara."""
    base = os.environ.get("XDG_RUNTIME_DIR")
    if not base or not os.path.isdir(base):
        base = f"/tmp/motion-recorder-{os.getuid()}"
    ruta = os.path.join(base, "motion-recorder", nombre_seguro(titulo))
    os.makedirs(ruta, mode=0o700, exist_ok=True)
    return ruta


def carpeta_entradas():
    """Carpeta privada (700, en tmpfs) con las entradas de ffmpeg."""
    base = os.environ.get("XDG_RUNTIME_DIR")
    if not base or not os.path.isdir(base):
        base = f"/tmp/motion-recorder-{os.getuid()}"
    ruta = os.path.join(base, "motion-recorder", ".entradas")
    os.makedirs(ruta, mode=0o700, exist_ok=True)
    os.chmod(ruta, 0o700)
    return ruta


def escribir_entrada(nombre, url, carpeta=None):
    """Escribe un archivo ffconcat (permisos 600) que apunta a la URL RTSP.

    Así la URL, que lleva la contraseña de la cámara, no aparece en la línea de
    comando de ffmpeg (visible con `ps` o `systemctl status`). Devuelve la ruta.
    """
    carpeta = carpeta or carpeta_entradas()
    ruta = os.path.join(carpeta, nombre_seguro(nombre) + ".ffconcat")
    texto = ("ffconcat version 1.0\n" + _linea_concat(url) +
             "option rtsp_transport tcp\noption timeout 10000000\n")
    tmp = ruta + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, texto.encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp, ruta)
    return ruta


def borrar_entrada(ruta):
    if not ruta:
        return
    try:
        os.remove(ruta)
    except FileNotFoundError:
        pass


# ffmpeg lee la URL del archivo ffconcat; las opciones RTSP van dentro de él.
OPCIONES_ENTRADA = ["-f", "concat", "-safe", "0",
                    "-protocol_whitelist", "file,rtsp,rtp,tcp,udp"]


def comando_ffmpeg(cfg, entrada, carpeta):
    """ffmpeg: video copiado, audio a AAC (MPEG-TS no admite G.711).

    Los segmentos cortan en keyframes, así que duran algo más que
    SEGMENT_SECONDS. `entrada` es un archivo ffconcat (ver escribir_entrada).
    """
    return [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning",
        # La C200 entrega timestamps desordenados; con el reloj local el audio
        # y el video salen alineados y sin avisos repetidos.
        "-use_wallclock_as_timestamps", "1",
        *OPCIONES_ENTRADA, "-i", entrada, "-map", "0",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "64k",
        "-af", "aresample=async=1:first_pts=0",
        "-f", "segment", "-segment_time", str(cfg["SEGMENT_SECONDS"]),
        "-segment_format", "mpegts", "-strftime", "1",
        os.path.join(carpeta, "%Y%m%d_%H%M%S" + EXT_SEGMENTO),
    ]


def listar_segmentos(carpeta):
    try:
        nombres = [n for n in os.listdir(carpeta) if n.endswith(EXT_SEGMENTO)]
    except FileNotFoundError:
        return []
    return sorted(os.path.join(carpeta, n) for n in nombres)


def limpiar_segmentos(carpeta, max_edad, max_archivos, ahora=None):
    """Borra segmentos más viejos que max_edad s o sobrantes sobre max_archivos."""
    ahora = time.time() if ahora is None else ahora
    segmentos = listar_segmentos(carpeta)
    borrar = set(segmentos[:-max_archivos]) if max_archivos > 0 else set(segmentos)
    for ruta in segmentos:
        try:
            if ahora - os.path.getmtime(ruta) > max_edad:
                borrar.add(ruta)
        except FileNotFoundError:
            pass
    borrados = 0
    for ruta in borrar:
        try:
            os.remove(ruta)
            borrados += 1
        except FileNotFoundError:
            pass
    return borrados


def espera_reintento(fallos):
    """Espera creciente: 5, 10, 20... s hasta ESPERA_MAX."""
    return min(5 * 2 ** max(fallos - 1, 0), ESPERA_MAX)


def es_fallo_auth(linea):
    return "401" in linea or "Unauthorized" in linea


class ContadorAuth:
    """Fallos de autenticación seguidos por cámara, compartidos entre procesos.

    El buffer y el detector usan las mismas credenciales: si una falla, la otra
    no debe seguir insistiendo hasta bloquear la cámara.
    """

    def __init__(self):
        self.n = 0
        self._lock = threading.Lock()

    def sumar(self):
        with self._lock:
            self.n += 1
            return self.n

    def reiniciar(self):
        with self._lock:
            self.n = 0


class SupervisorFFmpeg:
    """Mantiene un proceso ffmpeg vivo para una cámara, con reintentos."""

    etiqueta = "ffmpeg"

    def __init__(self, titulo, cfg, parar, comando=None, espera=espera_reintento,
                 pausa_auth=PAUSA_AUTH, auth=None):
        self.titulo = titulo
        self.cfg = cfg
        self.parar = parar
        self._comando = comando or self.comando
        self._espera = espera
        self._pausa_auth = pausa_auth
        self.auth = auth or ContadorAuth()
        self.ultimas = deque(maxlen=20)
        self.fallos = 0
        self.avisado = False
        self.sin_actividad = 30
        self.stdout = subprocess.DEVNULL
        self.entrada = None

    # --- a implementar por cada tipo de supervisor ---
    def comando(self):
        raise NotImplementedError

    def al_iniciar(self, proc):
        """Se llama tras lanzar ffmpeg (p. ej. para leer su stdout)."""

    def mantenimiento(self):
        """Tarea periódica mientras ffmpeg corre (~1 s)."""

    def ultima_actividad(self, inicio):
        """Instante (time.time) del último dato útil recibido."""
        return inicio

    # --- común ---
    def log(self, mensaje):
        print(f"[{self.titulo}] {mensaje}", file=sys.stderr, flush=True)

    def _limpiar_texto(self, texto):
        clave = self.cfg["CAM_PASS"]
        for variante in (clave, quote(clave, safe="")):
            if variante:
                texto = texto.replace(variante, "***")
        return texto

    def _leer_stderr(self, proc, estado):
        for linea in proc.stderr:
            linea = self._limpiar_texto(linea.rstrip())
            if not linea or any(r in linea for r in RUIDO_FFMPEG):
                continue
            if es_fallo_auth(linea):
                estado["auth"] = True
            self.ultimas.append(linea)
            self.log(f"ffmpeg: {linea}")

    def _detener(self, proc):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def _ejecutar_una_vez(self):
        """Lanza ffmpeg y espera a que termine. Devuelve (segundos, auth_fallo)."""
        inicio = time.time()
        estado = {"auth": False}
        proc = subprocess.Popen(
            self._comando(), stdin=subprocess.DEVNULL, stdout=self.stdout,
            stderr=subprocess.PIPE, text=False)
        proc.stderr = io.TextIOWrapper(proc.stderr, errors="replace")
        lector = threading.Thread(target=self._leer_stderr, args=(proc, estado),
                                  daemon=True)
        lector.start()
        try:
            self.al_iniciar(proc)
            while not self.parar.is_set() and proc.poll() is None:
                self.mantenimiento()
                if time.time() - self.ultima_actividad(inicio) > self.sin_actividad:
                    self.log("sin datos nuevos; reiniciando ffmpeg")
                    break
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            self._detener(proc)
            lector.join(timeout=2)
            proc.stderr.close()
            if proc.stdout:
                proc.stdout.close()
        return time.time() - inicio, estado["auth"]

    def ejecutar(self):
        try:
            self._ejecutar()
        finally:
            borrar_entrada(self.entrada)   # no dejar la URL con la contraseña

    def _ejecutar(self):
        while not self.parar.is_set():
            try:
                duracion, auth = self._ejecutar_una_vez()
            except OSError as e:
                avisar(f"[{self.titulo}] no se pudo lanzar ffmpeg: {e.strerror}")
                return
            if self.parar.is_set():
                break
            if duracion >= ESTABLE_TRAS:
                self.fallos = 0
                self.auth.reiniciar()
                if self.avisado:
                    avisar(f"[{self.titulo}] {self.etiqueta} restablecido")
                    self.avisado = False
            if auth:
                n = self.auth.sumar()
                self.log(f"fallo de autenticación ({n}/{MAX_FALLOS_AUTH})")
                if n >= MAX_FALLOS_AUTH:
                    avisar(f"[{self.titulo}] la cámara rechazó usuario/contraseña "
                           f"{MAX_FALLOS_AUTH} veces; se detiene el {self.etiqueta} "
                           "para no bloquearla. Revisa CAM_USER y CAM_PASS")
                    return
                espera = self._pausa_auth
            else:
                self.fallos += 1
                espera = self._espera(self.fallos)
                if self.fallos == 3 and not self.avisado:
                    avisar(f"[{self.titulo}] sin conexión con la cámara tras 3 intentos")
                    self.avisado = True
            self.log(f"ffmpeg terminó tras {duracion:.0f} s; reintento en {espera} s")
            if self.auth.n >= MAX_FALLOS_AUTH:
                return
            self.parar.wait(espera)


class GrabadorBuffer(SupervisorFFmpeg):
    """Buffer circular de segmentos de la cámara."""

    etiqueta = "buffer"

    def __init__(self, titulo, ip, cfg, parar, **kw):
        super().__init__(titulo, cfg, parar, **kw)
        self.carpeta = carpeta_buffer(titulo)
        self.url = construir_url(cfg, ip, cfg["STREAM_MAIN"])
        self.max_edad = cfg["BUFFER_SECONDS"]
        # tope duro por si el reloj salta: buffer + margen de 3 segmentos
        self.max_archivos = -(-cfg["BUFFER_SECONDS"] // cfg["SEGMENT_SECONDS"]) + 3
        self.sin_actividad = max(30, 3 * cfg["SEGMENT_SECONDS"])
        self._ultima_limpieza = 0.0

    def comando(self):
        self.entrada = escribir_entrada(f"{self.titulo}_main", self.url)
        return comando_ffmpeg(self.cfg, self.entrada, self.carpeta)

    def mantenimiento(self):
        ahora = time.time()
        if ahora - self._ultima_limpieza >= self.cfg["SEGMENT_SECONDS"]:
            limpiar_segmentos(self.carpeta, self.max_edad, self.max_archivos)
            self._ultima_limpieza = ahora

    def ultima_actividad(self, inicio):
        segmentos = listar_segmentos(self.carpeta)
        if segmentos:
            try:
                return max(inicio, os.path.getmtime(segmentos[-1]))
            except FileNotFoundError:
                pass
        return inicio


# ---------------------------------------------------------------------------
# Detector de movimiento (Task 3)
# ---------------------------------------------------------------------------

ANCHO, ALTO, FPS_DETECCION = 160, 90, 5
MAX_FRAMES_POR_SEGUNDO = 8   # tope ante ráfagas de frames duplicados
PIXELES = ANCHO * ALTO
DIF_PIXEL = 25          # niveles de gris que debe cambiar un píxel para contar
MAX_CAMBIO_LUZ = 600    # ‰: si cambia más de esto se asume un cambio de luz


BRILLO_NEGRO = 3   # brillo medio (0-255) por debajo del cual la imagen es negra


def brillo_medio(frame):
    """Brillo medio de un frame en gris (0-255)."""
    return sum(frame) // len(frame)


class DetectorNegro:
    """Detecta una imagen en negro sostenida (modo privacidad o lente tapada).

    Devuelve 'negro' una sola vez cuando la imagen lleva `segundos` en negro y
    'restablecido' cuando vuelve a verse. El estado se conserva entre
    reconexiones de ffmpeg para no repetir avisos.
    """

    def __init__(self, segundos, umbral=BRILLO_NEGRO):
        self.segundos, self.umbral = segundos, umbral
        self.desde = None
        self.avisado = False

    def procesar(self, brillo, t):
        if brillo <= self.umbral:
            if self.desde is None:
                self.desde = t
            if not self.avisado and t - self.desde >= self.segundos:
                self.avisado = True
                return "negro"
            return None
        self.desde = None
        if self.avisado:
            self.avisado = False
            return "restablecido"
        return None


def indices_analizados(zonas):
    """Índices de los píxeles (160x90) fuera de las zonas ignoradas.

    `zonas` son rectángulos (x, y, ancho, alto) en % de la imagen. Devuelve None
    si no hay zonas (se analiza todo).
    """
    if not zonas:
        return None
    ignorar = bytearray(PIXELES)
    for x, y, w, h in zonas:
        x0, x1 = x * ANCHO // 100, min(ANCHO, -(-(x + w) * ANCHO // 100))
        y0, y1 = y * ALTO // 100, min(ALTO, -(-(y + h) * ALTO // 100))
        for fila in range(y0, y1):
            ignorar[fila * ANCHO + x0:fila * ANCHO + x1] = b"\x01" * (x1 - x0)
    return [i for i in range(PIXELES) if not ignorar[i]]


def nivel_movimiento(anterior, actual, indices=None):
    """Píxeles que cambian entre dos frames, en ‰ (milésimas del total).

    Se resta el cambio medio de brillo, así un encendido de luz o el
    autoajuste de exposición de la cámara no cuentan como movimiento.
    """
    if indices is None:
        difs = [a - b for a, b in zip(actual, anterior)]
    else:
        difs = [actual[i] - anterior[i] for i in indices]
    media = sum(difs) / len(difs)
    cambiados = sum(1 for d in difs if abs(d - media) > DIF_PIXEL)
    return 1000 * cambiados // len(difs)


class DetectorMovimiento:
    """Convierte una secuencia de frames en eventos de inicio y fin.

    Inicio: al menos `confirmar` frames activos dentro de una ventana de
    2*confirmar frames (descarta destellos de un solo frame).
    Fin: `fin_segundos` sin ningún frame activo.
    """

    def __init__(self, umbral, confirmar=3, fin_segundos=5, zonas=None):
        self.indices = indices_analizados(zonas)
        self.umbral = umbral
        self.confirmar = confirmar
        self.fin_segundos = fin_segundos
        self.reiniciar()

    def reiniciar(self):
        """Olvida el frame previo (p. ej. tras reconectar)."""
        self.anterior = None
        self.ventana = deque(maxlen=2 * self.confirmar)
        self.en_evento = False
        self.ultimo_activo = None

    def procesar(self, frame, t):
        """Devuelve (nivel, estado, eventos).

        estado: 'quieto', 'activo' o 'luz'. eventos: lista de
        ('inicio', t) o ('fin', t).
        """
        if len(frame) != PIXELES:
            raise ValueError(f"frame de {len(frame)} bytes, se esperaban {PIXELES}")
        if self.anterior is None:
            self.anterior = frame
            return 0, "quieto", []
        nivel = nivel_movimiento(self.anterior, frame, self.indices)
        self.anterior = frame
        if nivel > MAX_CAMBIO_LUZ:
            estado = "luz"
        elif nivel >= self.umbral:
            estado = "activo"
        else:
            estado = "quieto"
        activo = estado == "activo"
        self.ventana.append((t, activo))
        eventos = []
        if not self.en_evento:
            if sum(a for _, a in self.ventana) >= self.confirmar:
                self.en_evento = True
                inicio = next(ti for ti, a in self.ventana if a)
                self.ultimo_activo = t
                eventos.append(("inicio", inicio))
        elif activo:
            self.ultimo_activo = t
        elif t - self.ultimo_activo >= self.fin_segundos:
            self.en_evento = False
            eventos.append(("fin", self.ultimo_activo))
            self.ventana.clear()
        return nivel, estado, eventos


def carpeta_estado():
    base = os.environ.get("XDG_RUNTIME_DIR")
    if not base or not os.path.isdir(base):
        base = f"/tmp/motion-recorder-{os.getuid()}"
    ruta = os.path.join(base, "motion-recorder", "estado")
    os.makedirs(ruta, mode=0o700, exist_ok=True)
    return ruta


def escribir_estado_camara(titulo, datos, carpeta=None):
    """Estado en vivo del detector (lo lee el panel). Escritura atómica."""
    ruta = os.path.join(carpeta or carpeta_estado(), nombre_seguro(titulo) + ".json")
    tmp = ruta + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(datos, f)
    os.replace(tmp, ruta)


def leer_estado_camara(titulo, carpeta=None):
    ruta = os.path.join(carpeta or carpeta_estado(), nombre_seguro(titulo) + ".json")
    try:
        with open(ruta, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def comando_detector(cfg, entrada):
    """ffmpeg -> frames en gris 160x90 a 5 fps por stdout (sin audio)."""
    return [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning",
        # Reloj local: algunas cámaras envían marcas de tiempo erróneas y el
        # filtro fps las rellenaría con cientos de frames duplicados por segundo.
        "-use_wallclock_as_timestamps", "1",
        *OPCIONES_ENTRADA, "-i", entrada, "-map", "0:v:0", "-an",
        "-vf", f"fps={FPS_DETECCION},scale={ANCHO}:{ALTO}:flags=area,format=gray",
        "-f", "rawvideo", "-pix_fmt", "gray", "-",
    ]


def leer_frames(flujo):
    """Genera frames de PIXELES bytes hasta que el flujo se cierra."""
    while True:
        frame = flujo.read(PIXELES)
        if len(frame) < PIXELES:
            return
        yield frame


def hora(t):
    return time.strftime("%H:%M:%S", time.localtime(t))


class VigiladorMovimiento(SupervisorFFmpeg):
    """Lee stream2 por pipe y emite eventos de movimiento."""

    etiqueta = "detector"

    def __init__(self, titulo, ip, cfg, parar, al_evento=None, depurar=False,
                 reloj=time.time, **kw):
        super().__init__(titulo, cfg, parar, **kw)
        self.reloj = reloj
        self._niveles = deque(maxlen=2 * cfg["MOTION_CONFIRM"])
        self._max_evento = 0
        self.url = construir_url(cfg, ip, cfg["STREAM_DETECT"])
        self.detector = DetectorMovimiento(
            cfg.get("UMBRALES", {}).get(titulo, cfg["MOTION_THRESHOLD"]),
            cfg["MOTION_CONFIRM"], cfg["MOTION_END_SECONDS"],
            zonas=cfg.get("MASCARAS", {}).get(titulo))
        self.exportar_estado = False
        self._estado_t = 0.0
        self._estado_niveles = []
        self.al_evento = al_evento or self._evento_por_defecto
        self.depurar = depurar
        self.stdout = subprocess.PIPE
        self.sin_actividad = 20
        self._ultimo_frame = 0.0
        self._procesados = deque()   # instantes de los frames del último segundo
        self.descartados = 0
        self._inicio_evento = None
        minutos = cfg.get("BLACK_ALERT_MINUTES", 0)
        self.negro = DetectorNegro(minutos * 60) if minutos > 0 else None

    def comando(self):
        self.entrada = escribir_entrada(f"{self.titulo}_detect", self.url)
        return comando_detector(self.cfg, self.entrada)

    def ultima_actividad(self, inicio):
        return max(inicio, self._ultimo_frame)

    def al_iniciar(self, proc):
        self.detector.reiniciar()
        threading.Thread(target=self._leer, args=(proc,), daemon=True).start()

    def _leer(self, proc):
        for frame in leer_frames(proc.stdout):
            t = self.reloj()
            self._ultimo_frame = t
            # Tope de seguridad: si en el último segundo ya se procesaron más
            # frames de los pedidos (con margen para la variación normal), se
            # descarta este para no gastar CPU en duplicados.
            while self._procesados and t - self._procesados[0] >= 1:
                self._procesados.popleft()
            if len(self._procesados) >= MAX_FRAMES_POR_SEGUNDO:
                self.descartados += 1
                continue
            self._procesados.append(t)
            nivel, estado, eventos = self.detector.procesar(frame, t)
            self._niveles.append(nivel)
            if self.detector.en_evento:
                self._max_evento = max(self._max_evento, nivel)
            brillo = brillo_medio(frame)
            if self.exportar_estado:
                self._estado_niveles.append(nivel)
                if t - self._estado_t >= 1:
                    escribir_estado_camara(self.titulo, {
                        "t": t, "niveles": self._estado_niveles,
                        "umbral": self.detector.umbral,
                        "en_evento": self.detector.en_evento, "brillo": brillo,
                        "negro": bool(self.negro and self.negro.desde is not None)})
                    self._estado_t, self._estado_niveles = t, []
            if self.negro is not None:
                cambio = self.negro.procesar(brillo, t)
                if cambio == "negro":
                    avisar(f"[{self.titulo}] la imagen lleva {self.negro.segundos // 60} "
                           "min en negro: ¿modo privacidad activado o lente tapada?")
                elif cambio == "restablecido":
                    avisar(f"[{self.titulo}] la imagen volvió a verse")
            if self.depurar:
                barra = "#" * min(nivel // 4, 40)
                marca = "EVENTO" if self.detector.en_evento else "      "
                print(f"[{self.titulo}] {hora(t)} nivel={nivel:4d}‰ "
                      f"umbral={self.detector.umbral} {estado:6s} {marca} "
                      f"brillo={brillo:3d} {barra}",
                      flush=True)
            for tipo, ti in eventos:
                self.al_evento(self.titulo, tipo, ti)

    def _evento_por_defecto(self, titulo, tipo, t):
        if tipo == "inicio":
            self._inicio_evento = t
            self._max_evento = max(self._niveles, default=0)
            self.log(f"movimiento INICIO {hora(t)}")
        else:
            dur = t - self._inicio_evento if self._inicio_evento else 0
            self.log(f"movimiento FIN {hora(t)} (duración {dur:.0f} s, nivel máximo "
                     f"{self._max_evento}‰, umbral {self.detector.umbral}‰)")


# ---------------------------------------------------------------------------
# Armado de clips (Task 4)
# ---------------------------------------------------------------------------

FORMATO_SEGMENTO = "%Y%m%d_%H%M%S"


def tiempo_de_segmento(ruta):
    """Hora de inicio de un segmento, a partir de su nombre (hora local)."""
    nombre = os.path.basename(ruta)[:-len(EXT_SEGMENTO)]
    try:
        return time.mktime(time.strptime(nombre, FORMATO_SEGMENTO))
    except ValueError:
        return None


def seleccionar_segmentos(carpeta, desde, hasta):
    """Segmentos del buffer que cubren [desde, hasta] (segundos epoch).

    Un segmento termina donde empieza el siguiente; el último, en su mtime.
    """
    ruta_t = [(r, tiempo_de_segmento(r)) for r in listar_segmentos(carpeta)]
    ruta_t = [(r, t) for r, t in ruta_t if t is not None]
    elegidos = []
    for i, (ruta, inicio) in enumerate(ruta_t):
        if i + 1 < len(ruta_t):
            fin = ruta_t[i + 1][1]
        else:
            try:
                fin = os.path.getmtime(ruta)
            except FileNotFoundError:
                continue
        if fin > desde and inicio < hasta:
            elegidos.append(ruta)
    return elegidos


def _linea_concat(ruta):
    return "file '" + ruta.replace("'", "'\\''") + "'\n"


def nombre_clip(titulo, desde):
    return f"{nombre_seguro(titulo)}_{time.strftime(FORMATO_SEGMENTO, time.localtime(desde))}.mp4"


MARGEN_RECORTE = 1.0   # s: el nombre del segmento redondea su hora al segundo


def recorte(t0, desde, hasta):
    """(inicio, duración) del recorte dentro de los segmentos unidos.

    `t0` es la hora de inicio del primer segmento (de su nombre, redondeada hacia
    abajo al segundo). Se empieza MARGEN_RECORTE antes de lo pedido para no
    perder pre-roll por ese redondeo. Sin recodificar, ffmpeg empieza además en el
    fotograma clave anterior (unos 2 s como mucho en las Tapo).
    """
    inicio = max(0.0, desde - t0 - MARGEN_RECORTE)
    return inicio, max(1.0, hasta - (t0 + inicio))


def armar_clip(titulo, carpeta, desde, hasta, destino, ffmpeg="ffmpeg"):
    """Une los segmentos con ffmpeg (copia de video y audio) y devuelve la ruta.

    Recorta la unión a [desde, hasta]: el clip dura lo pedido más, como mucho,
    el margen de redondeo y la distancia al fotograma clave anterior.

    Escribe a un archivo `.part` y lo renombra al terminar, para que nadie vea
    un clip a medias. Devuelve None si no hay segmentos o ffmpeg falla.
    """
    segmentos = seleccionar_segmentos(carpeta, desde, hasta)
    if not segmentos:
        print(f"[{titulo}] clip omitido: el buffer no tiene segmentos de "
              f"{hora(desde)} a {hora(hasta)}", file=sys.stderr, flush=True)
        return None
    os.makedirs(destino, mode=0o700, exist_ok=True)
    final = os.path.join(destino, nombre_clip(titulo, desde))
    base, ext = os.path.splitext(final)
    n = 1
    while os.path.exists(final):
        final = f"{base}_{n}{ext}"
        n += 1
    parcial = final + ".part"
    lista = final + ".lista"
    try:
        with open(lista, "w", encoding="utf-8") as f:
            f.writelines(_linea_concat(r) for r in segmentos)
        t0 = tiempo_de_segmento(segmentos[0])
        inicio, duracion = recorte(t0 if t0 is not None else desde, desde, hasta)
        r = subprocess.run(
            [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
             "-f", "concat", "-safe", "0", "-ss", f"{inicio:.3f}", "-i", lista,
             "-t", f"{duracion:.3f}", "-map", "0", "-c", "copy",
             "-movflags", "+faststart", "-f", "mp4", parcial],
            capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            print(f"[{titulo}] ffmpeg no pudo armar el clip: "
                  f"{r.stderr.strip()[-300:]}", file=sys.stderr, flush=True)
            return None
        os.replace(parcial, final)
        return final
    except (OSError, subprocess.SubprocessError) as e:
        print(f"[{titulo}] no se pudo armar el clip: {e}", file=sys.stderr, flush=True)
        return None
    finally:
        for tmp in (lista, parcial):
            try:
                os.remove(tmp)
            except FileNotFoundError:
                pass


class PlanificadorClips:
    """Decide qué ventanas de tiempo se convierten en clips.

    Cada evento de movimiento abre una ventana [inicio - pre, fin + post].
    Si el siguiente evento empieza antes de que termine esa ventana, se fusionan.
    Una ventana se entrega `margen` segundos después de su final, para que los
    segmentos que la cubren ya estén cerrados. Si supera `maximo` se trocea.
    """

    def __init__(self, pre, post, maximo, margen):
        self.pre, self.post, self.maximo, self.margen = pre, post, maximo, margen
        self._lock = threading.Lock()
        self._actual = None      # {"desde", "fin", "activo"}
        self._pendientes = []    # ventanas cerradas a la espera de su margen

    def evento(self, tipo, t):
        with self._lock:
            a = self._actual
            if tipo == "inicio":
                if a is None:
                    self._actual = {"desde": t - self.pre, "fin": None, "activo": True}
                elif a["activo"]:
                    return
                elif t - self.pre <= a["fin"] + self.post:
                    a["activo"], a["fin"] = True, None          # fusión
                else:
                    self._pendientes.append((a["desde"], a["fin"] + self.post))
                    self._actual = {"desde": t - self.pre, "fin": None, "activo": True}
            elif a is not None and a["activo"]:
                a["fin"], a["activo"] = t, False

    def _trocear(self, desde, hasta):
        piezas = []
        while hasta - desde > self.maximo:
            piezas.append((desde, desde + self.maximo))
            desde += self.maximo
        piezas.append((desde, hasta))
        return piezas

    def vaciar(self, ahora):
        """Al parar el servicio: todas las ventanas pendientes y la del evento en
        curso, cortadas en `ahora` (el post-roll futuro ya no se puede grabar)."""
        with self._lock:
            ventanas = [(d, min(h, ahora)) for d, h in self._pendientes]
            a = self._actual
            if a is not None:
                fin = ahora if a["activo"] else min(a["fin"] + self.post, ahora)
                ventanas.append((a["desde"], fin))
            self._pendientes, self._actual = [], None
        salida = []
        for d, h in ventanas:
            if h > d:
                salida += self._trocear(d, h)
        return salida

    def listos(self, ahora):
        """Ventanas (desde, hasta) que ya se pueden armar."""
        salida = []
        with self._lock:
            quedan = []
            for desde, hasta in self._pendientes:
                if ahora >= hasta + self.margen:
                    salida += self._trocear(desde, hasta)
                else:
                    quedan.append((desde, hasta))
            self._pendientes = quedan
            a = self._actual
            if a is not None:
                if a["activo"]:
                    while ahora >= a["desde"] + self.maximo + self.margen:
                        salida.append((a["desde"], a["desde"] + self.maximo))
                        a["desde"] += self.maximo
                else:
                    hasta = a["fin"] + self.post
                    if ahora >= hasta + self.margen:
                        salida += self._trocear(a["desde"], hasta)
                        self._actual = None
        return salida


class EstadoCamara:
    """Dato compartido: cuándo se generó el último clip de una cámara."""

    def __init__(self):
        self.ultimo_clip = time.time()


class VigilanteClips(threading.Thread):
    """Avisa si una cámara lleva demasiado tiempo sin generar clips.

    Puede indicar que el detector o el buffer dejaron de funcionar sin fallar.
    Avisa una vez por episodio y se rearma cuando vuelve a haber un clip.
    """

    def __init__(self, titulo, horas, estado, parar, cada=60):
        super().__init__(name=f"{titulo}-vigilante", daemon=True)
        self.titulo, self.horas, self.estado = titulo, horas, estado
        self.parar, self.cada = parar, cada
        self.avisado = False

    def revisar(self, ahora=None):
        ahora = time.time() if ahora is None else ahora
        sin_clips = ahora - self.estado.ultimo_clip
        if sin_clips > self.horas * 3600:
            if not self.avisado:
                avisar(f"[{self.titulo}] lleva {sin_clips / 3600:.0f} h sin generar clips. "
                       "Si no es normal, revisa el detector con --debug")
                self.avisado = True
        else:
            self.avisado = False

    def run(self):
        while not self.parar.wait(self.cada):
            self.revisar()


class ArmadorClips(threading.Thread):
    """Hilo que arma los clips cuando el planificador los da por listos."""

    def __init__(self, titulo, cfg, carpeta, planificador, parar, armar=armar_clip,
                 estado=None, esperar_buffer=None):
        super().__init__(name=f"{titulo}-clips", daemon=True)
        self.estado = estado
        self.esperar_buffer = esperar_buffer
        self.titulo, self.carpeta = titulo, carpeta
        self.destino = os.path.expanduser(cfg["CLIPS_DIR"])
        self.planificador, self.parar, self._armar = planificador, parar, armar

    def _armar_ventanas(self, ventanas, al_parar=False):
        for desde, hasta in ventanas:
            ruta = self._armar(self.titulo, self.carpeta, desde, hasta, self.destino)
            if ruta:
                if self.estado is not None:
                    self.estado.ultimo_clip = time.time()
                mb = os.path.getsize(ruta) / 1e6
                nota = ", al detener el servicio" if al_parar else ""
                print(f"[{self.titulo}] clip guardado: {ruta} "
                      f"({hasta - desde:.0f} s, {mb:.1f} MB{nota})", file=sys.stderr,
                      flush=True)

    def run(self):
        while not self.parar.wait(1):
            self._armar_ventanas(self.planificador.listos(time.time()))
        # Al parar: no perder el evento en curso ni los que esperaban su post-roll.
        ventanas = self.planificador.vaciar(time.time())
        if ventanas:
            if self.esperar_buffer is not None:
                self.esperar_buffer()        # que ffmpeg cierre el último segmento
            self._armar_ventanas(ventanas, al_parar=True)


# ---------------------------------------------------------------------------
# Cola local y subida a Google Drive (Task 5)
# ---------------------------------------------------------------------------

PATRON_CLIP = re.compile(
    r"^(?P<cam>.+?)_(?P<fecha>\d{8})_(?P<hora>\d{6})(?:_\d+)?\.mp4$")
ESPERA_SUBIDA_MIN = 30      # s tras el primer fallo de subida
ESPERA_SUBIDA_MAX = 900     # s, tope de la espera creciente
ESPERA_SUBIDA_GRAVE = 900   # s tras un fallo de autenticación, cuota o config
ESPERA_ARCHIVO_NUEVO = 2    # s sin modificar antes de considerar un clip completo
TIMEOUT_SUBIDA = 1800       # s máximos por clip

# Texto de rclone -> tipo de fallo. Se evalúan en este orden.
FALLOS_RCLONE = (
    ("cuota", ("storagequotaexceeded", "quota", "ratelimitexceeded")),
    ("config", ("didn't find section", "not found in config", "unknown remote")),
    ("auth", ("invalid_grant", "token expired", "failed to configure token",
              "couldn't fetch token", "oauth2", "unauthorized", "401",
              "insufficientpermissions", "access_denied", "forbidden", "403")),
)


def clasificar_error_rclone(texto):
    """'cuota', 'config', 'auth' o 'red' (cualquier otro fallo, reintentable)."""
    t = texto.lower()
    for tipo, patrones in FALLOS_RCLONE:
        if any(p in t for p in patrones):
            return tipo
    return "red"


def destino_remoto(remoto, nombre_archivo):
    """Carpeta remota de un clip: <remoto>/<cámara>/AAAA-MM-DD, o None."""
    m = PATRON_CLIP.match(nombre_archivo)
    if not m:
        return None
    f = m.group("fecha")
    return f"{remoto.rstrip('/')}/{m.group('cam')}/{f[:4]}-{f[4:6]}-{f[6:]}"


def listar_cola(carpeta, ahora=None, espera=ESPERA_ARCHIVO_NUEVO):
    """Clips terminados pendientes de subir, del más viejo al más nuevo."""
    ahora = time.time() if ahora is None else ahora
    try:
        nombres = os.listdir(carpeta)
    except FileNotFoundError:
        return []
    clips = []
    for n in nombres:
        ruta = os.path.join(carpeta, n)
        if not PATRON_CLIP.match(n):
            continue
        try:
            mtime = os.path.getmtime(ruta)
        except FileNotFoundError:
            continue
        if ahora - mtime >= espera:
            clips.append((mtime, ruta))
    return [r for _, r in sorted(clips)]


def glob_literal(nombre):
    """Escapa un nombre para usarlo como filtro de rclone sin comodines."""
    return re.sub(r"([\\*?\[\]{}])", r"\\\1", nombre)


def espera_subida(fallos):
    return min(ESPERA_SUBIDA_MIN * 2 ** max(fallos - 1, 0), ESPERA_SUBIDA_MAX)


def comprobar_drive(remoto, rclone="rclone"):
    """Comprueba que el remoto existe y responde. Devuelve (ok, detalle)."""
    if remoto.startswith("/"):
        existente = remoto
        while existente != "/" and not os.path.isdir(existente):
            existente = os.path.dirname(existente)
        ok = os.access(existente, os.W_OK)
        return ok, "carpeta local " + ("accesible" if ok else "no escribible")
    nombre = remoto.partition(":")[0]
    try:
        r = subprocess.run([rclone, "about", nombre + ":", "--ask-password=false"],
                           capture_output=True, text=True, timeout=45,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"no se pudo ejecutar rclone: {e}"
    if r.returncode != 0:
        ultima = (r.stderr.strip().splitlines() or ["sin detalle"])[-1]
        return False, f"{clasificar_error_rclone(r.stderr)}: {ultima[:150]}"
    libre = next((l.split(":", 1)[1].strip() for l in r.stdout.splitlines()
                  if l.startswith("Free")), "?")
    return True, f"remoto '{nombre}' accesible, libre {libre}"


class SubidorDrive(threading.Thread):
    """Sube los clips de la cola con rclone y borra el local solo si salió bien."""

    def __init__(self, cfg, parar, rclone="rclone", espera=espera_subida,
                 pausa_grave=ESPERA_SUBIDA_GRAVE, sondeo=5):
        super().__init__(name="subidor", daemon=True)
        self.remoto = cfg.get("DESTINO_SUBIDA") or cfg["RCLONE_REMOTE"]
        self.cifrado = bool(cfg.get("ENCRYPT_CLIPS"))
        self._tipo_ok = None    # el remoto cifrado se comprueba una vez
        self.carpeta = os.path.expanduser(cfg["CLIPS_DIR"])
        self.parar, self.rclone = parar, rclone
        self._espera, self._pausa_grave, self._sondeo = espera, pausa_grave, sondeo
        self.max_mb = cfg.get("LOCAL_QUEUE_MAX_MB")
        self.notificar_subida = bool(cfg.get("NOTIFY_UPLOAD"))
        self.fallos = 0
        self.avisado = False
        self.aviso_tope = False

    def log(self, mensaje):
        print(f"[subida] {mensaje}", file=sys.stderr, flush=True)

    def aplicar_tope(self):
        """Evita que una subida atascada llene el disco."""
        if not self.max_mb:
            return []
        borrados = aplicar_tope_cola(self.carpeta, self.max_mb)
        if borrados:
            self.log(f"cola sobre el tope de {self.max_mb} MB; se borraron los clips "
                     f"más viejos sin subir: {', '.join(borrados)}")
            if not self.aviso_tope:
                avisar(f"la cola de clips superó {self.max_mb} MB sin poder subirse; "
                       f"se borraron {len(borrados)} clips antiguos")
                self.aviso_tope = True
        else:
            self.aviso_tope = False
        return borrados

    def comprobar_cifrado(self):
        """Con el cifrado activo, el remoto tiene que ser de tipo crypt: si no, los
        clips subirían en claro aunque el panel diga lo contrario."""
        if not self.cifrado:
            return True, None
        if self._tipo_ok is None:
            try:
                tipo = tipo_remoto(self.remoto, self.rclone)
            except (OSError, subprocess.SubprocessError) as e:
                return False, f"no se pudo comprobar el remoto cifrado: {e}"
            self._tipo_ok = (tipo == "crypt", tipo)
        ok, tipo = self._tipo_ok
        if not ok:
            return False, (f"RCLONE_CRYPT_REMOTE no es un remoto de tipo crypt "
                           f"(es {tipo or 'inexistente'}); no se sube nada en claro")
        return True, None

    def verificar_cifrado(self, ruta, destino):
        """rclone no puede comparar hashes a través de crypt: `cryptcheck` cifra
        el archivo local con el nonce del remoto y compara el resultado."""
        try:
            r = subprocess.run(
                [self.rclone, "cryptcheck", os.path.dirname(ruta), destino,
                 "--include", glob_literal(os.path.basename(ruta)), "--one-way",
                 "--ask-password=false", "--log-level", "ERROR"],
                capture_output=True, text=True, timeout=TIMEOUT_SUBIDA,
                stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as e:
            return False, "red", f"no se pudo verificar el cifrado: {e}"
        if r.returncode == 0:
            return True, None, destino
        ultima = (r.stderr.strip().splitlines() or ["sin detalle"])[-1][:200]
        return False, clasificar_error_rclone(r.stderr), f"verificación del cifrado: {ultima}"

    def subir(self, ruta):
        """Sube un clip. Devuelve (ok, tipo_de_fallo, detalle)."""
        destino = destino_remoto(self.remoto, os.path.basename(ruta))
        if destino is None:
            return False, "config", "nombre de clip no reconocido"
        ok, motivo = self.comprobar_cifrado()
        if not ok:
            return False, "config", motivo
        cmd = [self.rclone, "copy", ruta, destino, "--ask-password=false",
               "--stats", "0", "--log-level", "ERROR", "--retries", "1",
               "--low-level-retries", "5", "--contimeout", "20s", "--timeout", "60s"]
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                    text=True, errors="replace")
        except OSError as e:
            return False, "config", f"no se pudo ejecutar rclone: {e.strerror}"
        inicio = time.time()
        while proc.poll() is None:
            if self.parar.is_set() or time.time() - inicio > TIMEOUT_SUBIDA:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                proc.stderr.close()
                return False, "red", "interrumpida"
            time.sleep(0.2)
        error = proc.stderr.read()
        proc.stderr.close()
        if proc.returncode == 0:
            return self.verificar_cifrado(ruta, destino) if self.cifrado else (True, None, destino)
        ultima = (error.strip().splitlines() or ["sin detalle"])[-1][:200]
        return False, clasificar_error_rclone(error), ultima

    def procesar_cola(self):
        """Sube todo lo pendiente. Devuelve la espera (s) si hubo un fallo."""
        for ruta in listar_cola(self.carpeta):
            if self.parar.is_set():
                return 0
            ok, tipo, detalle = self.subir(ruta)
            if ok:
                os.remove(ruta)    # solo tras una subida verificada por rclone
                self.log(f"subido {os.path.basename(ruta)} -> {detalle}"
                         f"{' (cifrado)' if self.cifrado else ''}")
                if self.notificar_subida:
                    avisar(f"clip subido a Drive: {os.path.basename(ruta)}")
                if self.avisado:
                    avisar("subida a Drive restablecida")
                    self.avisado = False
                self.fallos = 0
                continue
            self.fallos += 1
            self.log(f"fallo ({tipo}) con {os.path.basename(ruta)}: {detalle}")
            if tipo in ("auth", "cuota", "config"):
                if not self.avisado:
                    avisar({"auth": "Drive rechazó la autenticación: revisa el remoto "
                                    "con 'rclone config reconnect'",
                            "cuota": "Drive sin espacio o con límite de tasa",
                            "config": "configuración de rclone inválida"}[tipo]
                           + f". Los clips quedan en {self.carpeta}")
                    self.avisado = True
                return self._pausa_grave
            if self.fallos == 3 and not self.avisado:
                avisar(f"sin conexión con Drive; los clips quedan en {self.carpeta}")
                self.avisado = True
            return self._espera(self.fallos)
        return 0

    def run(self):
        while not self.parar.is_set():
            self.aplicar_tope()
            espera = self.procesar_cola() or self._sondeo
            self.parar.wait(espera)


# ---------------------------------------------------------------------------
# Retención en Drive y control de espacio (Task 6)
# ---------------------------------------------------------------------------

PRIMERA_RETENCION = 120      # s tras arrancar antes de la primera pasada
INTERVALO_RETENCION = 86400  # s entre pasadas (una vez al día)
REINTENTO_RETENCION = 3600   # s tras un fallo


class ErrorRclone(Exception):
    def __init__(self, tipo, detalle):
        super().__init__(f"{tipo}: {detalle}")
        self.tipo, self.detalle = tipo, detalle


def _rclone(args, rclone="rclone", timeout=900):
    return subprocess.run([rclone] + args + ["--ask-password=false"],
                          capture_output=True, text=True, timeout=timeout,
                          stdin=subprocess.DEVNULL)


def _error_de(r):
    ultima = (r.stderr.strip().splitlines() or ["sin detalle"])[-1][:200]
    return ErrorRclone(clasificar_error_rclone(r.stderr), ultima)


def hora_modificacion(texto):
    """ModTime de rclone (ISO 8601, a veces con nanosegundos) a epoch."""
    texto = re.sub(r"(\.\d{6})\d+", r"\1", texto).replace("Z", "+00:00")
    return datetime.datetime.fromisoformat(texto).timestamp()


def listar_remoto(remoto, rclone="rclone"):
    """Clips .mp4 del remoto como [{'ruta', 'bytes', 'mtime'}]. Vacío si no existe."""
    r = _rclone(["lsjson", remoto, "-R", "--files-only", "--no-mimetype",
                 "--include", "*.mp4"], rclone)
    if r.returncode == 3:        # directory not found: aún no se ha subido nada
        return []
    if r.returncode != 0:
        raise _error_de(r)
    return [{"ruta": e["Path"], "bytes": e["Size"], "mtime": hora_modificacion(e["ModTime"])}
            for e in json.loads(r.stdout or "[]")]


def aplicar_retencion(remoto, dias, simular=False, rclone="rclone", ahora=None):
    """Borra de `remoto` los .mp4 con más de `dias` días y las carpetas vacías.

    Solo toca archivos *.mp4 dentro de `remoto` (la configuración obliga a que
    sea una carpeta concreta). Con `simular` no borra nada. En Drive el borrado
    es definitivo (sin papelera), así el espacio se libera de inmediato.
    """
    ahora = time.time() if ahora is None else ahora
    archivos = listar_remoto(remoto, rclone)
    viejos = [a for a in archivos if a["mtime"] < ahora - dias * 86400]
    res = {"total": len(archivos), "viejos": len(viejos),
           "bytes": sum(a["bytes"] for a in viejos), "borrado": False,
           "rutas": [a["ruta"] for a in viejos]}
    if simular:
        return res
    if viejos:
        r = _rclone(["delete", remoto, "--min-age", f"{dias}d", "--include", "*.mp4",
                     "--drive-use-trash=false"], rclone)
        if r.returncode != 0:
            raise _error_de(r)
        res["borrado"] = True
    r = _rclone(["rmdirs", remoto, "--leave-root"], rclone)
    if r.returncode not in (0, 3):
        raise _error_de(r)
    return res


def aplicar_tope_cola(carpeta, max_mb):
    """Si la cola local supera `max_mb`, borra los clips más viejos hasta bajar
    del tope. Conserva siempre el más reciente. Devuelve los nombres borrados."""
    clips = listar_cola(carpeta, espera=0)
    tamanos = {}
    for ruta in clips:
        try:
            tamanos[ruta] = os.path.getsize(ruta)
        except FileNotFoundError:
            pass
    total = sum(tamanos.values())
    borrados = []
    for ruta in clips[:-1]:
        if total <= max_mb * 1024 * 1024:
            break
        try:
            os.remove(ruta)
        except FileNotFoundError:
            continue
        total -= tamanos.get(ruta, 0)
        borrados.append(os.path.basename(ruta))
    return borrados


def ruta_estado():
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(base, "motion-recorder", "retencion")


def leer_ultima_retencion(ruta):
    try:
        with open(ruta, encoding="utf-8") as f:
            return float(f.read().strip())
    except (OSError, ValueError):
        return None


def guardar_ultima_retencion(ruta, t):
    os.makedirs(os.path.dirname(ruta), mode=0o700, exist_ok=True)
    with open(ruta, "w", encoding="utf-8") as f:
        f.write(f"{t:.0f}\n")


class RetencionDiaria(threading.Thread):
    """Aplica la retención una vez al día (se acuerda de la última pasada)."""

    def __init__(self, cfg, parar, rclone="rclone", estado=None,
                 primera=PRIMERA_RETENCION, intervalo=INTERVALO_RETENCION,
                 reintento=REINTENTO_RETENCION, aplicar=aplicar_retencion):
        super().__init__(name="retencion", daemon=True)
        self.destinos, self.dias = destinos(cfg), cfg["RETENTION_DAYS"]
        self.parar, self.rclone = parar, rclone
        self.estado = estado or ruta_estado()
        self.primera, self.intervalo, self.reintento = primera, intervalo, reintento
        self._aplicar = aplicar
        self.avisado = False

    def espera_inicial(self, ahora=None):
        ahora = time.time() if ahora is None else ahora
        ultima = leer_ultima_retencion(self.estado)
        if ultima is None:
            return self.primera
        return max(self.primera, ultima + self.intervalo - ahora)

    def pasada(self):
        """Una pasada de retención. Devuelve la espera hasta la siguiente."""
        fallo = None
        for d in self.destinos:        # se sigue con los demás aunque uno falle
            try:
                res = self._aplicar(d["remoto"], self.dias, rclone=self.rclone)
            except (ErrorRclone, OSError, subprocess.SubprocessError, ValueError) as e:
                print(f"[retención] fallo en {d['remoto']}: {e}", file=sys.stderr, flush=True)
                fallo = fallo or e
                continue
            print(f"[retención] {d['remoto']}: {res['total']} clips; borrados "
                  f"{res['viejos'] if res['borrado'] else 0} con más de {self.dias} días "
                  f"({res['bytes'] / 1e6:.1f} MB)", file=sys.stderr, flush=True)
        if fallo is not None:
            if not self.avisado:
                avisar(f"no se pudo aplicar la retención en Drive: {fallo}")
                self.avisado = True
            return self.reintento
        self.avisado = False
        guardar_ultima_retencion(self.estado, time.time())
        return self.intervalo

    def run(self):
        espera = self.espera_inicial()
        while not self.parar.wait(espera):
            espera = self.pasada()


def tamano_humano(n):
    for unidad in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unidad == "TB":
            return f"{n:.0f} {unidad}" if unidad == "B" else f"{n:.1f} {unidad}"
        n /= 1024


def comando_status(cfg, rclone="rclone"):
    """Muestra el espacio usado en Drive, los clips vencidos y la cola local."""
    dias, codigo = cfg["RETENTION_DAYS"], 0
    print("Clips nuevos: " + ("cifrados" if cfg.get("ENCRYPT_CLIPS") else "sin cifrar")
          + f" -> {cfg.get('DESTINO_SUBIDA') or cfg['RCLONE_REMOTE']}")
    for d in destinos(cfg):
        remoto = d["remoto"]
        print(f"Drive{' (cifrado)' if d['cifrado'] else ''}: {remoto}")
        try:
            archivos = listar_remoto(remoto, rclone)
        except ErrorRclone as e:
            print(f"  [FALLA] no se pudo listar: {e}")
            codigo = 1
            continue
        ahora = time.time()
        vencidos = [a for a in archivos if a["mtime"] < ahora - dias * 86400]
        print(f"  clips         : {len(archivos)} ({tamano_humano(sum(a['bytes'] for a in archivos))})")
        if archivos:
            masviejo = min(a["mtime"] for a in archivos)
            print(f"  el más antiguo: hace {(ahora - masviejo) / 86400:.1f} días")
        print(f"  retención     : {dias} días; vencidos {len(vencidos)} "
              f"({tamano_humano(sum(a['bytes'] for a in vencidos))}) se borrarán en la "
              "próxima pasada")
    remoto = cfg["RCLONE_REMOTE"]
    r = _rclone(["about", remoto, "--json"], rclone, timeout=60)
    if r.returncode == 0:
        try:
            a = json.loads(r.stdout)
            print(f"  cuenta        : usado {tamano_humano(a['used'])} de "
                  f"{tamano_humano(a['total'])}; libre {tamano_humano(a['free'])}")
        except (KeyError, ValueError):
            pass
    ultima = leer_ultima_retencion(ruta_estado())
    print("  última pasada : " + (time.strftime("%Y-%m-%d %H:%M", time.localtime(ultima))
                                  if ultima else "nunca"))
    carpeta = os.path.expanduser(cfg["CLIPS_DIR"])
    cola = listar_cola(carpeta, espera=0)
    peso = sum(os.path.getsize(c) for c in cola if os.path.exists(c))
    print(f"Cola local: {carpeta}")
    print(f"  pendientes    : {len(cola)} ({tamano_humano(peso)} de "
          f"{cfg['LOCAL_QUEUE_MAX_MB']} MB de tope)")
    return codigo


def comando_retencion(cfg, simular, rclone="rclone"):
    dias, codigo = cfg["RETENTION_DAYS"], 0
    for d in destinos(cfg):
        remoto = d["remoto"]
        try:
            res = aplicar_retencion(remoto, dias, simular=simular, rclone=rclone)
        except ErrorRclone as e:
            print(f"error en {remoto}: {e}", file=sys.stderr)
            codigo = 1
            continue
        print(f"{remoto}: {res['total']} clips; {res['viejos']} con más de {dias} días "
              f"({tamano_humano(res['bytes'])})")
        for ruta in res["rutas"]:
            print(("  se borraría: " if simular else "  borrado: ") + ruta)
    if simular:
        print("Simulación: no se borró nada.")
    elif codigo == 0:
        guardar_ultima_retencion(ruta_estado(), time.time())
    return codigo


def ejecutar_servicio(cfg, camaras, buffer=True, detector=True, depurar=False):
    """Corre buffer y/o detector por cámara hasta recibir SIGINT o SIGTERM."""
    parar = threading.Event()
    for senal in (signal.SIGINT, signal.SIGTERM):
        signal.signal(senal, lambda *_: parar.set())
    hilos = []
    armadores = []
    for titulo, ip in camaras.items():
        auth = ContadorAuth()
        piezas = []
        if buffer:
            piezas.append(GrabadorBuffer(titulo, ip, cfg, parar, auth=auth))
            print(f"[{titulo}] buffer en {piezas[-1].carpeta}", file=sys.stderr,
                  flush=True)
        if detector:
            vigilador = VigiladorMovimiento(titulo, ip, cfg, parar, auth=auth,
                                            depurar=depurar)
            vigilador.exportar_estado = not depurar
            piezas.append(vigilador)
            if buffer and not depurar:
                plan = PlanificadorClips(cfg["PRE_ROLL"], cfg["POST_ROLL"],
                                         cfg["MAX_CLIP_SECONDS"],
                                         2 * cfg["SEGMENT_SECONDS"])

                def al_evento(tit, tipo, t, v=vigilador, plan=plan):
                    v._evento_por_defecto(tit, tipo, t)
                    plan.evento(tipo, t)

                vigilador.al_evento = al_evento
                estado = EstadoCamara()
                armador = ArmadorClips(titulo, cfg, piezas[0].carpeta, plan, parar,
                                       estado=estado)
                armadores.append((armador, piezas[0]))
                if cfg["NO_CLIPS_ALERT_HOURS"] > 0:
                    vigilante = VigilanteClips(titulo, cfg["NO_CLIPS_ALERT_HOURS"],
                                               estado, parar)
                    vigilante.start()
                    hilos.append(vigilante)
        for pieza in piezas:
            h = threading.Thread(target=pieza.ejecutar,
                                 name=f"{titulo}-{pieza.etiqueta}", daemon=True)
            h.start()
            hilos.append(h)
            pieza.hilo = h
    for armador, buffer_cam in armadores:
        armador.esperar_buffer = lambda h=buffer_cam.hilo: h.join(timeout=10)
        armador.start()
        hilos.append(armador)
    if buffer and detector and not depurar:
        subidor = SubidorDrive(cfg, parar)
        subidor.start()
        hilos.append(subidor)
        retencion = RetencionDiaria(cfg, parar)
        retencion.start()
        hilos.append(retencion)
    while not parar.is_set() and any(h.is_alive() for h in hilos):
        parar.wait(1)
    parar.set()
    # Plazo común para terminar (la unidad systemd da 30 s): los armadores
    # todavía tienen que guardar el clip del evento que estuviera en curso.
    limite = time.time() + 25
    for h in hilos:
        h.join(timeout=max(0.1, limite - time.time()))
    return 0


# ---------------------------------------------------------------------------
# Comandos
# ---------------------------------------------------------------------------

def comando_check(cfg, camaras):
    fallos = 0
    print("Dependencias:")
    ausentes = faltan_dependencias()
    for dep in DEPENDENCIAS:
        if dep in ausentes:
            print(f"  [FALLA] {dep}: no está instalado o no está en PATH")
        else:
            print(f"  [ok]    {dep}: {shutil.which(dep)}")
    fallos += len(ausentes)

    print("Cámaras:")
    for titulo, ip in camaras.items():
        print(f"  {titulo} ({ip})")
        print(f"    grabación : {construir_url(cfg, ip, cfg['STREAM_MAIN'], True)}")
        print(f"    detección : {construir_url(cfg, ip, cfg['STREAM_DETECT'], True)}")
        ok, detalle = sondear_rtsp(ip, cfg["CAM_PORT"])
        print(f"    RTSP      : [{'ok' if ok else 'FALLA'}] {detalle}")
        fallos += 0 if ok else 1

    print("Drive:")
    print("  clips nuevos: " + ("cifrados" if cfg.get("ENCRYPT_CLIPS") else "sin cifrar"))
    for d in destinos(cfg):
        ok, detalle = comprobar_drive(d["remoto"])
        if ok and d["cifrado"]:
            tipo = tipo_remoto(d["remoto"])
            if tipo != "crypt":
                ok, detalle = False, f"no es un remoto de tipo crypt (es {tipo or 'inexistente'})"
        print(f"  destino   : {d['remoto']}{' (cifrado)' if d['cifrado'] else ''}")
        print(f"  acceso    : [{'ok' if ok else 'FALLA'}] {detalle}")
        fallos += 0 if ok else 1

    if fallos:
        print(f"\nLa comprobación encontró {fallos} problema(s).")
        return 1
    print("\nTodo en orden.")
    return 0


def crear_parser():
    p = argparse.ArgumentParser(
        prog="motion_recorder.py",
        description="Graba clips de movimiento de cámaras Tapo y los sube a Drive.")
    p.add_argument("--config", default=CONFIG_POR_DEFECTO,
                   help=f"ruta del config (por defecto {CONFIG_POR_DEFECTO})")
    p.add_argument("--camera", metavar="NOMBRE",
                   help="limitar a una cámara de CAMERAS")
    p.add_argument("--check", action="store_true",
                   help="validar config, dependencias y respuesta RTSP")
    p.add_argument("--status", action="store_true",
                   help="espacio usado en Drive, clips vencidos y cola local")
    p.add_argument("--retention", action="store_true",
                   help="aplicar ahora la retención en Drive y salir")
    p.add_argument("--dry-run", action="store_true",
                   help="con --retention: mostrar qué se borraría sin borrar")
    p.add_argument("--debug", action="store_true",
                   help="solo detector, imprime el nivel de movimiento de cada "
                        "frame para calibrar MOTION_THRESHOLD")
    return p


def main(argv=None):
    args = crear_parser().parse_args(argv)
    try:
        cfg = cargar_config(args.config)
        camaras = seleccionar_camaras(cfg, args.camera)
        if args.dry_run and not args.retention:
            raise ConfigError("--dry-run solo se usa junto con --retention")
        if args.check:
            return comando_check(cfg, camaras)
        if args.status:
            return comando_status(cfg)
        if args.retention:
            return comando_retencion(cfg, args.dry_run)
        ausentes = faltan_dependencias()
        if ausentes:
            raise ConfigError("faltan programas: " + ", ".join(ausentes))
    except ConfigError as e:
        avisar(f"error: {e}")
        return 1
    if args.debug:
        return ejecutar_servicio(cfg, camaras, buffer=False, depurar=True)
    return ejecutar_servicio(cfg, camaras)


if __name__ == "__main__":
    sys.exit(main())
