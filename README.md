# motion-recorder

Graba clips de video (con audio) cuando una cámara Tapo detecta movimiento y
los sube a Google Drive con `rclone`. No usa la app ni la nube de TP-Link.

**Estado:** en uso con tres cámaras Tapo, con panel web local. Falta la
calibración con un día completo y de noche. El diseño, las tareas y la hoja de
ruta están en `PLAN.md`; el contexto para agentes, en `AGENTS.md`.

## Por qué existe

La cámara de Sala (Tapo C200) no tiene tarjeta SD (las anteriores se dañaron)
ni Tapo Care. Este servicio guarda los eventos de movimiento en Drive
(plan de 200 GB, retención de 7 días).

## Cómo funciona

```
cámara ─ stream1 (1080p, audio) ─► buffer de segmentos en RAM (tmpfs) ─┐
cámara ─ stream2 (baja res.)  ─► detector de movimiento ──► eventos ───┤
                                                                       ▼
                       clip MP4 (pre-roll + evento + post-roll) en la cola local
                                                                       ▼
                         rclone ─► Google Drive ─► borrado del clip local
                                          └─► retención diaria (7 días)
```

- **Buffer:** `ffmpeg` copia el video de `stream1` en segmentos `.ts` de unos 10 s
  y pasa el audio G.711 a AAC. Conserva los últimos `BUFFER_SECONDS`.
- **Detector:** lee frames en gris de 160x90 a 5 fps de `stream2` y mide qué
  fracción de la imagen cambia entre frames, compensando cambios de brillo.
- **Clips:** une los segmentos que cubren el evento y los recorta a
  `PRE_ROLL` + evento + `POST_ROLL`, sin recodificar. El inicio se adelanta 1 s
  (la hora del segmento se redondea al segundo) y, como el video empieza en un
  fotograma clave, puede incluir hasta unos 2 s más. Los eventos cercanos se
  fusionan en un solo clip. Al detener o reiniciar el servicio (también al
  guardar desde el panel) se guarda el clip del movimiento que estuviera en
  curso, cortado en ese momento.
- **Subida:** `rclone copy` verifica el hash y el clip local se borra solo si la
  subida salió bien. Sin red o con un fallo de autenticación, el clip queda en la
  cola y se reintenta con espera creciente.
- **Retención:** una vez al día se borran de Drive los `.mp4` con más de
  `RETENTION_DAYS` días y las carpetas vacías.

## Requisitos

- Linux con systemd de usuario
- `ffmpeg` y `rclone`
- `python3` (solo biblioteca estándar)
- Una cuenta de cámara creada en la app Tapo y el micrófono activo (para el audio)

## Inicio rápido

1. Copia `recorder.conf.example` a `~/.config/motion-recorder/recorder.conf`,
   ajusta usuario, contraseña e IP, y ejecuta `chmod 600` sobre el archivo.
2. Configura el remoto de Drive (sección más abajo).
3. Comprueba: `./motion_recorder.py --check`.
4. Instala el servicio (sección más abajo).

## Configuración

Vive fuera del repositorio, en `~/.config/motion-recorder/recorder.conf`
(`chmod 600`). Es un subconjunto de bash (`CLAVE=valor` y arreglos) que un
parser propio lee sin ejecutar nada; no se usa `source`.

| Parámetro | Defecto | Descripción |
|---|---|---|
| `CAM_USER`, `CAM_PASS` | obligatorios | Cuenta de cámara de la app Tapo |
| `CAM_PORT` | 554 | Puerto RTSP |
| `CAMERAS` | obligatorio | Arreglo de `"Título\|IP"` |
| `STREAM_MAIN`, `STREAM_DETECT` | `stream1`, `stream2` | Ruta que se graba y ruta que se analiza |
| `MOTION_THRESHOLD` | 8 | Sensibilidad en ‰ de la imagen que cambia; menor = más sensible |
| `MOTION_CONFIRM` | 3 | Frames con movimiento (de los últimos 2x) para abrir un evento |
| `MOTION_END_SECONDS` | 5 | Segundos sin movimiento para cerrarlo |
| `PRE_ROLL`, `POST_ROLL` | 10, 15 | Segundos incluidos antes y después del evento |
| `MAX_CLIP_SECONDS` | 120 | Duración máxima de un clip; los eventos largos se trocean |
| `SEGMENT_SECONDS` | 10 | Duración nominal de los segmentos del buffer |
| `BUFFER_SECONDS` | 180 | Cuánto se conserva en RAM (mínimo `MAX_CLIP_SECONDS` + 3 segmentos) |
| `CLIPS_DIR` | `~/.local/share/motion-recorder/clips` | Cola local de clips |
| `RCLONE_REMOTE` | `gdrive:MotionRecorder` | Remoto y carpeta de destino; nunca la raíz |
| `RCLONE_CRYPT_REMOTE` | vacío | Remoto `crypt` con carpeta para los clips cifrados |
| `ENCRYPT_CLIPS` | 0 | 1 = subir cifrados los clips nuevos (se cambia también desde el panel) |
| `RETENTION_DAYS` | 7 | Días que se conservan los clips en Drive |
| `LOCAL_QUEUE_MAX_MB` | 2048 | Tope de la cola local; al superarlo se borran los más viejos |
| `NOTIFY_UPLOAD` | 0 | 1 = avisar de cada clip subido |
| `MOTION_THRESHOLDS` | vacío | Umbral propio por cámara: `"Cámara\|N"` |
| `MOTION_MASKS` | vacío | Zonas ignoradas: `"Cámara\|x,y,ancho,alto"` en % de la imagen |
| `PANEL_PORT` | 8790 | Puerto del panel web (solo 127.0.0.1) |
| `NO_CLIPS_ALERT_HOURS` | 0 | Avisar si una cámara pasa tantas horas sin clips (0 = no) |
| `BLACK_ALERT_MINUTES` | 10 | Avisar si la imagen pasa tantos minutos en negro, por ejemplo con el modo privacidad (0 = no) |

## Uso

- `./motion_recorder.py --check`: valida la configuración, `ffmpeg`, `rclone`,
  la respuesta RTSP de cada cámara y el acceso al remoto de Drive. La comprobación
  RTSP no envía credenciales, así que no prueba usuario y contraseña.
- `./motion_recorder.py`: buffer, detector, armado de clips, subida y retención.
- `./motion_recorder.py --status`: espacio usado en Drive, clips vencidos y cola local.
- `./motion_recorder.py --retention [--dry-run]`: aplica la retención ahora; con
  `--dry-run` solo muestra qué se borraría.
- `./motion_recorder.py --debug`: solo el detector, imprime el nivel de cada frame.
- `--camera NOMBRE` limita cualquiera de ellos a una cámara.

## Instalar como servicio (systemd de usuario)

```
systemctl --user link ~/Projects/motion-recorder/systemd/motion-recorder.service
systemctl --user enable --now motion-recorder
systemctl --user status motion-recorder
journalctl --user -u motion-recorder -f
```

La unidad usa `%h/Projects/motion-recorder/motion_recorder.py`; si clonaste el
repositorio en otra ruta, edita `ExecStart`. Reinicia solo si el proceso falla
(`Restart=on-failure`). Si se agotan los intentos de autenticación con la cámara,
el programa termina sin error y no se reinicia, para no bloquearla. Para que
arranque sin abrir sesión (mini PC): `loginctl enable-linger $USER`.

Para quitarlo: `systemctl --user disable --now motion-recorder` y
`systemctl --user unlink motion-recorder`.

## Panel web

Panel local (solo `127.0.0.1`) con dos vistas:

- **Detector:** nivel de movimiento en vivo por cámara con la línea del umbral,
  sensibilidad global y umbral propio por cámara, zonas ignoradas dibujadas
  sobre la imagen de la cámara y la lista de eventos de las últimas 24 h con su
  nivel máximo. "Guardar" valida y escribe `recorder.conf` y reinicia el servicio.
- **Clips en Drive:** los clips por cámara y día, con reproducción en el
  navegador, descarga y borrado de clips uno por uno. El borrado no quita las
  carpetas que queden vacías: lo hace la retención diaria, para no chocar con
  una subida en curso.

Tiene tema claro, oscuro o "sistema" (sigue al escritorio); la elección se
guarda en el navegador.
  El borrado manual los manda a la papelera de Drive, donde se pueden recuperar
  durante 30 días; el espacio se libera cuando Google vacía la papelera.

```
./panel.py --url        # imprime la URL de acceso (con el token)
systemctl --user link ~/Projects/motion-recorder/systemd/motion-recorder-panel.service
systemctl --user enable --now motion-recorder-panel
```

- Puerto: `PANEL_PORT` (por defecto 8790).
- Acceso con un token guardado en `~/.config/motion-recorder/panel.token` (600).
  La primera visita con la URL de `--url` deja una cookie de 30 días. Para
  invalidar los accesos, borra ese archivo y reinicia el panel.
- El panel nunca muestra ni devuelve credenciales y solo puede cambiar la
  sensibilidad, las zonas y el pre/post-roll. Comprueba la cabecera `Host` y
  rechaza peticiones de otros orígenes.
- Las imágenes salen del buffer, sin abrir conexiones nuevas con la cámara. Los
  videos se leen de Drive con `rclone cat` y solo si están en el listado.
- Para usarlo desde fuera de esta máquina hará falta un túnel con autenticación
  (pendiente, para la mini PC).

## Calibrar la sensibilidad

El servicio registra cada evento con su nivel máximo:

```
journalctl --user -u motion-recorder | grep "movimiento"
... movimiento FIN 16:36:33 (duración 8 s, nivel máximo 80‰, umbral 8‰)
```

- En Sala medimos reposo de 0 a 2 ‰ y una persona pasando de 27 a 80 ‰.
- Si hay falsas alarmas (luces, persianas, mascotas), revisa el nivel máximo de
  esos eventos y sube `MOTION_THRESHOLD` por encima de ellos.
- Si se escapan movimientos reales, bájalo. Usa `--debug` para ver el nivel de
  cada frame (con el servicio parado, o la cámara tendrá más conexiones abiertas).
- Con el modo privacidad de la app Tapo la cámara sigue enviando video, pero en
  negro: no habrá clips. El servicio avisa tras `BLACK_ALERT_MINUTES` y otra vez
  cuando la imagen vuelve. `--debug` muestra el brillo de cada frame (0 a 255).
- Los cambios de brillo global (encender una luz) se compensan y un cambio de más
  del 60 % de la imagen se trata como luz y se ignora.

## Configurar Google Drive (client ID propio)

El client ID compartido de rclone se retira durante 2026, así que hace falta uno
propio.

1. En <https://console.cloud.google.com/> crea un proyecto y activa la
   **Google Drive API**.
2. En *Google Auth Platform* configura la pantalla de consentimiento (tipo
   externo), añade solo el scope `https://www.googleapis.com/auth/drive.file` y
   **publícala en producción**. En modo "Testing", Google caduca el token de
   renovación a los 7 días y la subida fallaría cada semana. Para poder
   publicar, Google pide en *Branding* una página de inicio, una política de
   privacidad y un dominio autorizado. Este repo incluye `index.md` y
   `PRIVACY.md` para publicarlos con GitHub Pages
   (`https://<usuario>.github.io/<repo>/`, dominio autorizado
   `<usuario>.github.io`).
3. Crea unas credenciales *ID de cliente OAuth* de tipo **aplicación de
   escritorio** y copia el client ID y el secreto.
4. Ejecuta `rclone config`, crea un remoto (p. ej. `motion`) de tipo `drive`,
   pega el client ID y el secreto y elige el scope `drive.file` (solo acceso a
   los archivos que crea la aplicación). `root_folder_id` es una opción
   avanzada: déjala vacía. Usa ese nombre en `RCLONE_REMOTE`
   (`motion:TapoCameras`).
5. En una máquina sin navegador, ejecuta `rclone authorize "drive" "<token>"`
   desde otra máquina y pega el resultado.
6. Comprueba con `./motion_recorder.py --check`.

Con `drive.file` el remoto solo ve lo que él mismo creó. Si ya tienes archivos
creados por otro client ID, ese remoto no los verá.

## Cifrar los clips

Opcional. Con el cifrado activo, Google (o quien entre en tu cuenta de Drive) solo
ve archivos ilegibles: se cifran el contenido y los nombres. Se puede activar y
desactivar cuando se quiera, desde el panel (pestaña Clips) o con `ENCRYPT_CLIPS`.
Los clips ya subidos no cambian: el panel muestra los de los dos destinos (los
cifrados con un candado) y la retención limpia los dos.

1. Crea el remoto cifrado con `rclone config`: `n` (nuevo), nombre `motioncrypt`,
   tipo `crypt`, `remote` = `motion:TapoCameras-cifrado` (una carpeta nueva del
   mismo remoto de Drive), `filename_encryption` = `standard`,
   `directory_name_encryption` = `true`, y deja que rclone **genere** la
   contraseña y la sal (opción `g`). **Guarda las dos en un gestor de
   contraseñas**: sin ellas los clips cifrados no se pueden recuperar.
2. En `recorder.conf`: `RCLONE_CRYPT_REMOTE="motioncrypt:TapoCameras"`.
3. `./motion_recorder.py --check` debe dar `[ok]` en los dos destinos.
4. Activa el interruptor "Cifrar los clips nuevos" en el panel (o
   `ENCRYPT_CLIPS=1` y reinicia el servicio).

Detalles:
- Antes de borrar el clip local, `rclone cryptcheck` compara el archivo subido con
  el local (crypt no permite comparar hashes de otra forma).
- Si `RCLONE_CRYPT_REMOTE` no es de tipo `crypt`, el servicio no sube nada y avisa:
  nunca sube en claro algo que debía ir cifrado.
- La contraseña de crypt queda en `rclone.conf` ofuscada, no cifrada: protege de
  Drive, no de alguien con acceso a esta PC.
- El cifrado añade unos 30 KB por clip y no cambia el uso de CPU de forma apreciable.

## Varias cámaras

Añade una línea por cámara a `CAMERAS` y reinicia el servicio:

```
CAMERAS=(
    "Sala|192.168.1.12"
    "Cocina|192.168.1.13"
)
```

- Todas comparten `CAM_USER` y `CAM_PASS`, así que las cámaras deben usar la misma
  cuenta de cámara de la app Tapo.
- Cada cámara abre dos conexiones RTSP (`stream1` y `stream2`). Medido en una
  C200: `stream1` acepta **2 conexiones simultáneas** (el servicio ocupa una, así
  que solo cabe otro visor a la vez) y la tercera se rechaza con "Operation not
  permitted"; `stream2` aceptó 3 a la vez (no se probó el tope). Las conexiones
  extra no cortaron al servicio. No se midió si la app Tapo del móvil usa uno de
  esos cupos. Otros modelos y firmwares pueden variar.
- Costo medido (buffer de 180 s): con una cámara, unos 9 % de un núcleo, 121 MB
  de RAM y unos 20 MB de tmpfs; con tres, unos 26 % de un núcleo y 194 MB de RAM.
  El tmpfs depende de la escena: unos 0,9 MB por segmento de 10 s con imagen
  normal y menos de 0,1 MB con la imagen en negro.
- Los clips van a `RCLONE_REMOTE/<cámara>/AAAA-MM-DD/`.
- Las cámaras que solo se alcanzan por el protocolo propio de Tapo (`tapo://`,
  que usa la contraseña de la nube de Tapo y no la de la cuenta de cámara) tendrían
  que pasar por un relé como go2rtc. El programa no lo soporta hoy: espera una
  URL RTSP directa a la cámara.

## Migrar a otra máquina (mini PC)

1. Instala `ffmpeg`, `rclone` y `python3`, y clona el repositorio.
2. Copia `recorder.conf` a `~/.config/motion-recorder/` y ajusta las IP si cambian.
3. Autoriza `rclone` en la máquina nueva (con `rclone authorize` desde otra si no
   tiene navegador) con el mismo client ID. Cada equipo tiene su propio token.
4. `./motion_recorder.py --check` y luego instala el servicio con
   `loginctl enable-linger $USER` para que arranque sin sesión.
5. No ejecutes el servicio en las dos máquinas a la vez con la misma carpeta de
   destino: se duplicarían los clips.

## Seguridad

- La configuración y los secretos viven fuera del repositorio. Nada imprime la
  contraseña en logs ni en mensajes, y el parser del config no ejecuta código.
- La URL RTSP (con la contraseña) no se pasa a `ffmpeg` en la línea de comando:
  va en un archivo `ffconcat` con permisos 600 dentro de
  `$XDG_RUNTIME_DIR/motion-recorder/.entradas/` (tmpfs), que se borra al parar.
  `ps` y `systemctl status` ya no muestran la contraseña. Se descartó un relé
  go2rtc porque su servidor RTSP y su API no piden contraseña a las conexiones
  locales, y la API devuelve las URL de las cámaras con la contraseña.
- Con el scope `drive.file` y una carpeta de destino obligatoria, la retención no
  puede borrar nada fuera de `RCLONE_REMOTE` (y `RCLONE_CRYPT_REMOTE`, si está), y
  solo toca archivos `.mp4`.
- El borrado de la retención es definitivo (sin papelera de Drive).

## Pruebas

```
python3 -m unittest discover -s tests
```

Cubren el parser, el detector con frames sintéticos, el armado de clips con
`ffmpeg`, la subida (con un `rclone` falso y con una carpeta local), la retención
y la unidad de systemd. No requieren cámara ni Drive.

## Licencia

MIT. Ver `LICENSE`.
