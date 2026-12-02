#!/usr/bin/env python3
"""motion-recorder: graba clips cuando una cámara Tapo detecta movimiento.

Task 1: configuración, validación y comprobación (--check).
Task 2: buffer circular de segmentos de la cámara (stream principal).
Solo biblioteca estándar; ffmpeg y rclone son programas externos.
"""

import argparse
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
    "PRE_ROLL": (int, 10),
    "POST_ROLL": (int, 15),
    "MAX_CLIP_SECONDS": (int, 120),
    "SEGMENT_SECONDS": (int, 10),
    "BUFFER_SECONDS": (int, 90),
    "RCLONE_REMOTE": (str, "gdrive:MotionRecorder"),
    "RETENTION_DAYS": (int, 7),
    "LOCAL_QUEUE_MAX_MB": (int, 2048),
}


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
            cfg[clave] = defecto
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
        elif not valor:
            raise ConfigError(f"{clave} no puede estar vacía")
        cfg[clave] = valor

    if not 1 <= cfg["CAM_PORT"] <= 65535:
        raise ConfigError("CAM_PORT debe estar entre 1 y 65535")
    if cfg["SEGMENT_SECONDS"] < 2:
        raise ConfigError("SEGMENT_SECONDS debe ser al menos 2")
    minimo = cfg["PRE_ROLL"] + 2 * cfg["SEGMENT_SECONDS"]
    if cfg["BUFFER_SECONDS"] < minimo:
        raise ConfigError(
            f"BUFFER_SECONDS debe ser al menos PRE_ROLL + 2 segmentos ({minimo})")
    cfg["CAMERAS"] = _parsear_camaras(cfg["CAMERAS"])
    return cfg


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


def comando_ffmpeg(cfg, url, carpeta):
    """ffmpeg: video copiado, audio a AAC (MPEG-TS no admite G.711).

    Los segmentos cortan en keyframes, así que duran algo más que
    SEGMENT_SECONDS. La URL con la contraseña es visible en la lista de
    procesos del mismo usuario mientras corre.
    """
    return [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning",
        "-rtsp_transport", "tcp", "-timeout", "10000000",
        # La C200 entrega timestamps desordenados; con el reloj local el audio
        # y el video salen alineados y sin avisos repetidos.
        "-use_wallclock_as_timestamps", "1",
        "-i", url, "-map", "0",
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


class GrabadorBuffer:
    """Mantiene ffmpeg corriendo para una cámara y rota sus segmentos."""

    def __init__(self, titulo, ip, cfg, parar, comando=None, espera=espera_reintento,
                 pausa_auth=PAUSA_AUTH):
        self.titulo = titulo
        self.cfg = cfg
        self.parar = parar
        self.carpeta = carpeta_buffer(titulo)
        self.url = construir_url(cfg, ip, cfg["STREAM_MAIN"])
        self._comando = comando or (lambda: comando_ffmpeg(cfg, self.url, self.carpeta))
        self._espera = espera
        self._pausa_auth = pausa_auth
        self.max_edad = cfg["BUFFER_SECONDS"]
        # tope duro por si el reloj salta: buffer + margen de 3 segmentos
        self.max_archivos = -(-cfg["BUFFER_SECONDS"] // cfg["SEGMENT_SECONDS"]) + 3
        self.ultimas = deque(maxlen=20)
        self.fallos = 0
        self.fallos_auth = 0
        self.avisado = False
        self.sin_actividad = max(30, 3 * cfg["SEGMENT_SECONDS"])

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

    def _ultima_actividad(self, inicio):
        segmentos = listar_segmentos(self.carpeta)
        if segmentos:
            try:
                return max(inicio, os.path.getmtime(segmentos[-1]))
            except FileNotFoundError:
                pass
        return inicio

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
            self._comando(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, text=True, errors="replace")
        lector = threading.Thread(target=self._leer_stderr, args=(proc, estado),
                                  daemon=True)
        lector.start()
        ultima_limpieza = 0.0
        try:
            while not self.parar.is_set() and proc.poll() is None:
                ahora = time.time()
                if ahora - ultima_limpieza >= self.cfg["SEGMENT_SECONDS"]:
                    limpiar_segmentos(self.carpeta, self.max_edad, self.max_archivos)
                    ultima_limpieza = ahora
                if ahora - self._ultima_actividad(inicio) > self.sin_actividad:
                    self.log("sin segmentos nuevos; reiniciando ffmpeg")
                    break
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            self._detener(proc)
            lector.join(timeout=2)
        return time.time() - inicio, estado["auth"]

    def ejecutar(self):
        while not self.parar.is_set():
            try:
                duracion, auth = self._ejecutar_una_vez()
            except OSError as e:
                avisar(f"[{self.titulo}] no se pudo lanzar ffmpeg: {e.strerror}")
                return
            if self.parar.is_set():
                break
            if duracion >= ESTABLE_TRAS:
                self.fallos = self.fallos_auth = 0
                if self.avisado:
                    avisar(f"[{self.titulo}] grabación restablecida")
                    self.avisado = False
            if auth:
                self.fallos_auth += 1
                self.log(f"fallo de autenticación ({self.fallos_auth}/{MAX_FALLOS_AUTH})")
                if self.fallos_auth >= MAX_FALLOS_AUTH:
                    avisar(f"[{self.titulo}] la cámara rechazó usuario/contraseña "
                           f"{MAX_FALLOS_AUTH} veces; se detiene este buffer para no "
                           "bloquearla. Revisa CAM_USER y CAM_PASS")
                    return
                espera = self._pausa_auth
            else:
                self.fallos += 1
                espera = self._espera(self.fallos)
                if self.fallos == 3 and not self.avisado:
                    avisar(f"[{self.titulo}] sin conexión con la cámara tras 3 intentos")
                    self.avisado = True
            self.log(f"ffmpeg terminó tras {duracion:.0f} s; reintento en {espera} s")
            self.parar.wait(espera)


def ejecutar_buffers(cfg, camaras):
    """Corre un buffer por cámara hasta recibir SIGINT o SIGTERM."""
    parar = threading.Event()
    for senal in (signal.SIGINT, signal.SIGTERM):
        signal.signal(senal, lambda *_: parar.set())
    hilos = []
    for titulo, ip in camaras.items():
        g = GrabadorBuffer(titulo, ip, cfg, parar)
        print(f"[{titulo}] buffer en {g.carpeta}", file=sys.stderr, flush=True)
        h = threading.Thread(target=g.ejecutar, name=titulo, daemon=True)
        h.start()
        hilos.append(h)
    while not parar.is_set() and any(h.is_alive() for h in hilos):
        parar.wait(1)
    parar.set()
    for h in hilos:
        h.join(timeout=10)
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
    return p


def main(argv=None):
    args = crear_parser().parse_args(argv)
    try:
        cfg = cargar_config(args.config)
        camaras = seleccionar_camaras(cfg, args.camera)
        if args.check:
            return comando_check(cfg, camaras)
        ausentes = faltan_dependencias()
        if ausentes:
            raise ConfigError("faltan programas: " + ", ".join(ausentes))
    except ConfigError as e:
        avisar(f"error: {e}")
        return 1
    return ejecutar_buffers(cfg, camaras)


if __name__ == "__main__":
    sys.exit(main())
