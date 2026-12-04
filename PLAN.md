# Plan: clips de movimiento a Google Drive

## Problema

La cámara de Sala (Tapo C200) no tiene SD ni Tapo Care, y las tarjetas
anteriores se dañaron. Se quiere guardar en Google Drive los clips de movimiento
sin usar la app de TP-Link. La solución debe ser ligera y poder pasar luego a las
4 cámaras y a una mini PC.

## Requisitos

- Empezar solo con Sala; configuración preparada para más cámaras.
- Detección por software, con detector propio y sin dependencias pesadas.
- Clips con audio.
- Retención de 7 días en Drive (plan de 200 GB).
- Corre en la PC actual y es portable a una mini PC.
- Sin apps ni nube de TP-Link.
- Configuración propia: `~/.config/motion-recorder/recorder.conf`.

## Antecedentes

- La C200 entrega RTSP en `stream1` (1080p) y `stream2` (baja resolución). El
  audio va incluido si el micrófono está activo en la app Tapo.
- El audio suele ser G.711 (`pcm_alaw`), que MP4 no admite: se pasa a AAC y el
  video se copia sin recodificar.
- `rclone` soporta Drive. El client ID compartido se retira durante 2026, así que
  hay que crear uno propio en Google Cloud. Sin navegador: `rclone authorize`
  desde otra máquina.
- Tras varios intentos fallidos de autenticación la cámara se bloquea unos
  minutos.

## Diseño

```mermaid
flowchart LR
    CAM[C200 RTSP] -->|stream1 copy| BUF[ffmpeg segmentos de 10 s en tmpfs]
    CAM -->|stream2 gris 160x90 a 5 fps| DET[Detector Python por diferencia de frames]
    DET -->|inicio y fin de evento| CLIP[ffmpeg concat: pre-roll + evento + post-roll]
    BUF --> CLIP
    CLIP --> Q[Cola local de clips]
    Q --> UP[rclone copy a Drive]
    UP --> RET[rclone delete --min-age 7d]
```

Piezas:

- `motion_recorder.py`: buffer, detector y generación de clips. Solo biblioteca
  estándar; `ffmpeg` y `rclone` como programas externos.
- `systemd/motion-recorder.service`: servicio de usuario con reinicio automático.
- `recorder.conf.example`: configuración de ejemplo.

## Tareas

### Task 1: Configuración y esqueleto del grabador
- Objetivo: script que lee `recorder.conf` con un parser seguro (sin ejecutar
  código arbitrario), valida dependencias y cámara, y construye las URLs de
  `stream1` y `stream2`.
- Guía: avisos con `notify-send` y stderr.
- Pruebas: configuración faltante, comando ausente y cámara inexistente dan
  error claro.
- Demo: `motion_recorder.py --check` imprime las URLs sin la contraseña,
  confirma que `ffmpeg` y `rclone` existen y que Sala responde por RTSP.

### Task 2: Buffer circular de segmentos
- Objetivo: mantener los últimos 60 a 90 s de `stream1` en segmentos de 10 s.
- Hecho. Decisiones medidas en la cámara real: segmentos `.ts` con video
  copiado y audio a AAC (MPEG-TS no guarda `pcm_alaw`), `-use_wallclock_as_timestamps 1`
  (la C200 da timestamps desordenados) y segmentos de 10 a 12 s porque cortan en
  keyframes. Tras 3 fallos de autenticación seguidos se detiene el buffer.
- Guía: `ffmpeg -c copy -f segment` hacia `$XDG_RUNTIME_DIR/motion-recorder/`
  (tmpfs), nombres con marca de tiempo, borrado de los viejos y reinicio de
  `ffmpeg` si el stream se cae.
- Pruebas: RAM acotada, rotación correcta y reconexión tras cortar la red.
- Demo: aparecen segmentos nuevos cada 10 s y los viejos desaparecen.

### Task 3: Detector de movimiento
- Objetivo: leer frames en gris 160x90 a 5 fps de `stream2` por pipe, calcular la
  diferencia entre frames, aplicar umbral configurable y ventana de confirmación
  contra parpadeos de luz, y cerrar el evento tras N segundos sin movimiento.
- Hecho. `MOTION_THRESHOLD` está en ‰ de la imagen que cambia. Medido en Sala:
  reposo 0 a 2 ‰, persona pasando 27 a 80 ‰ (umbral por defecto 8). Pendiente
  verificar con una sombra o persiana reales.
- Guía: modo `--debug` que imprima el nivel de movimiento para calibrar.
- Pruebas: unitarias con frames sintéticos (estático, cambio brusco, parpadeo) y
  prueba real.
- Demo: al pasar frente a la cámara se imprime inicio y fin del movimiento; una
  sombra o persiana no dispara nada.

### Task 4: Armado del clip con audio
- Objetivo: elegir los segmentos que cubren pre-roll, evento y post-roll y unirlos
  con `ffmpeg -f concat`, copiando el video y pasando el audio a AAC.
- Hecho. Los clips quedan en `CLIPS_DIR` (por defecto
  `~/.local/share/motion-recorder/clips`), escritos como `.part` y renombrados al
  terminar. Actualizado después: el clip se recorta a la ventana pedida (ver hoja
  de ruta, punto 4). Antes se copiaban segmentos completos, hasta ~12 s más
  por cada extremo que la ventana pedida. `BUFFER_SECONDS` debe ser al menos
  `MAX_CLIP_SECONDS + 3 segmentos` (por defecto 180 s, unos 25 a 30 MB de RAM).
  Al parar el servicio se guarda el evento que esté en curso (hoja de ruta, punto 4).
- Guía: `-movflags +faststart`, nombre `Sala_YYYYmmdd_HHMMSS.mp4`, duración
  máxima y fusión de eventos seguidos.
- Pruebas: reproducible con audio y video sincronizados, incluye los segundos
  previos.
- Demo: un movimiento genera un clip local reproducible con `mpv`.

### Task 5: Subida a Google Drive con rclone
- Objetivo: subir cada clip a `MotionRecorder/Sala/AAAA-MM-DD/` y borrar el local
  solo tras una subida correcta.
- Hecho. La cola es `CLIPS_DIR`: un hilo sube con `rclone copy` (verifica
  hashes) y borra el local solo con código de salida 0. Los fallos se clasifican
  en red (reintento 30 s, 60 s... hasta 15 min), y autenticación, cuota o
  configuración (aviso con `notify-send` y reintento cada 15 min). `RCLONE_REMOTE`
  se valida para que nunca apunte a la raíz.
- Guía: cola local con reintentos con espera creciente. Documentar en el README
  la creación del client ID propio y `rclone config` (scope `drive.file`).
- Pruebas: sin red el clip queda en cola y se sube al volver; un fallo de
  autenticación alerta y no borra nada.
- Demo: el clip aparece en el Drive del usuario.

### Task 6: Retención de 7 días y control de espacio
- Objetivo: `rclone delete --min-age 7d` y `rclone rmdirs` periódicos (una vez al
  día), tope de tamaño de la cola local y vaciado de papelera (`rclone cleanup` o
  `--drive-use-trash=false`) para que el borrado libere espacio.
- Hecho. `--retention [--dry-run]` y `--status`; el servicio aplica la retención
  una vez al día (recuerda la última pasada en `~/.local/state/motion-recorder/`).
  Usa `rclone delete --min-age --include "*.mp4" --drive-use-trash=false` y
  `rclone rmdirs --leave-root`; no se usa `rclone cleanup` porque vaciaría toda la
  papelera. Probado en Drive con archivos de 10, 6 y 0 días: solo se borró el de
  10 días y la papelera no cambió.
- Pruebas: con archivos de prueba antiguos solo se borran los de más de 7 días.
- Demo: un comando muestra el espacio usado y los clips antiguos desaparecen.

### Task 7: Servicio systemd y notificaciones
- Objetivo: `systemd/motion-recorder.service` con `Restart=on-failure` y logs
  sin contraseñas.
- Hecho: unidad `systemd/motion-recorder.service` (validada con
  `systemd-analyze`), `NOTIFY_UPLOAD` y `NO_CLIPS_ALERT_HOURS`. Instalada y
  probada: matar un `ffmpeg` (se relanza solo en menos de 20 s), `restart`, matar
  el proceso principal (systemd lo reinicia en 10 s, sin `ffmpeg` huérfanos) y
  reinicio del PC (arranca solo, 0 reinicios). Sin contraseñas en el journal.
  La contraseña RTSP ya no es visible en la línea de comando (hoja de ruta, punto 1).
- Guía: opcionalmente, notificación del último clip subido o alerta si no hay
  clips por un tiempo anormal.
- Pruebas: reiniciar el servicio, matar `ffmpeg`, reiniciar sesión.
- Demo: `systemctl --user status motion-recorder` activo y funcionando sin
  intervención.

### Task 8: Calibración, documentación y extensión
- Objetivo: calibrar el umbral con un día real de uso, completar el README
  (instalación, parámetros, migración a mini PC), probar con una segunda cámara
  RTSP midiendo CPU y RAM, y documentar cómo añadir cámaras `tapo:` vía go2rtc.
- Avance: README completo (parámetros, calibración, varias cámaras, migración a
  mini PC, seguridad) y el log de cada evento incluye su nivel máximo y el umbral.
  Medido con una cámara: 9 % de un núcleo, 121 MB de RAM, 20 MB de tmpfs.
  Pendiente: calibrar con un día real y con persiana o sombra, y probar una segunda
  cámara (todas comparten `CAM_USER` y `CAM_PASS`; si las cuentas difieren hay que
  añadir credenciales por cámara).
- Demo: se añaden dos cámaras más a `CAMERAS` y todas graban clips tras reiniciar
  el servicio.

## Riesgos

- Calibrar el detector para evitar falsas alarmas (usar `--debug`).
- Bloqueo de la cámara por intentos de autenticación fallidos.
- El audio depende de tener el micrófono activo en la app Tapo.

## Hoja de ruta (acordada con el usuario, en este orden)
1. **Hecho: contraseña fuera de la línea de comando de `ffmpeg`.** La URL va en un
   archivo `ffconcat` (600, en tmpfs). go2rtc descartado: su RTSP y su API no
   piden contraseña desde localhost y la API expone las URL con contraseña.
2. **Hecho: panel web** (`panel.py`, `panel_web/`, `systemd/motion-recorder-panel.service`).
   - Vista Detector: nivel en vivo, sensibilidad global y por cámara, zonas
     ignoradas, eventos de 24 h plegables por cámara.
   - Vista Clips: listado de Drive por día, reproducción, descarga y borrado
     **uno por uno** (a la papelera de Drive; el servidor solo acepta una ruta del
     listado y no borra carpetas para no chocar con una subida en curso).
   - Temas claro, oscuro y "sistema".
   - Solo `127.0.0.1`, token en cookie, comprobación de `Host` y `Origin`.
3. **Hecho: recorte de los clips y evento en curso al parar.**
   - El clip se recorta a `[desde, hasta]` con `-ss`/`-t` sobre la unión de
     segmentos, sin recodificar. Las Tapo dan un fotograma clave cada 2 s; el
     inicio se adelanta 1 s por el redondeo del nombre del segmento. Medido: una
     ventana de 20 s da un clip de 21 s (antes, 31 s).
   - Al recibir SIGTERM, cada armador espera a que el buffer cierre su último
     segmento y guarda las ventanas pendientes y la del evento en curso, cortadas
     en ese instante. El servicio da 25 s en total para terminar (la unidad, 30).
4. **Hecho (pendiente de activar en la PC del usuario): cifrado con `rclone crypt`,
   activable y desactivable.**
   - `RCLONE_CRYPT_REMOTE` (remoto crypt con carpeta) y `ENCRYPT_CLIPS` (0/1). El
     panel lo cambia con un interruptor y reinicia el servicio.
   - Hay dos destinos: los clips nuevos van al activo, pero el panel, `--status` y
     la retención usan siempre los dos, así que cambiar el interruptor no deja
     clips huérfanos.
   - Verificación con `rclone cryptcheck` antes de borrar el local. Si el remoto
     cifrado no es de tipo crypt, no se sube nada.
   - Probado con un remoto crypt sobre carpetas locales (`tests/test_cifrado.py`):
     contenido y nombres ilegibles, reproducción con rangos, borrado y retención.
5. **Migración a la mini PC:** pendiente hasta tenerla. Incluye el acceso al panel
   desde fuera con un túnel con autenticación.

Descartado: credenciales distintas por cámara (todas usan la misma cuenta).
Guardado aparte: rama `onvif` (eventos de la cámara), no se usará de momento.
Fuera de alcance: Techo (TC80 solar de batería, sin RTSP).

## Ideas futuras (sin planificar)

### Paneles (hechos)
El panel de clips y el de sensibilidad se unieron en un solo panel web: ver la
hoja de ruta, punto 2. Elegida la opción del panel propio en Python que usa
`rclone lsjson` y `rclone cat`, sin OAuth nuevo. Referencia de calibración: en
Sala, una persona pasando da de 36 a 131 ‰ y el reposo de 0 a 2 ‰.

### Cifrado (hecho)
Ver la hoja de ruta, punto 4, y la sección "Cifrar los clips" del README.

### Otras mejoras anotadas
- ~~Credenciales por cámara~~: descartado, todas las cámaras usan la misma cuenta.
- ~~Relé local (go2rtc)~~: descartado (ver hoja de ruta, punto 1). Seguiría
  haciendo falta para cámaras que solo se alcanzan por `tapo://`.
- **Eventos de la cámara** (ONVIF o pytapo): probado en la rama `onvif`; la
  detección de personas podría servir como filtro opcional.
- ~~Recorte exacto de los clips~~ y ~~vaciar el evento en curso al parar~~: hechos
  (hoja de ruta, punto 3).
- **Pruebas del JavaScript del panel:** hoy no hay pruebas automáticas de la
  interfaz; solo del servidor.
