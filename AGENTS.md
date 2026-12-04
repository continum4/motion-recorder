# Contexto para agentes: motion-recorder

Lee esto primero. El diseño completo y las tareas están en `PLAN.md`.

## Propósito

Servicio que graba clips con audio cuando hay movimiento en una cámara Tapo y
los sube a Google Drive con `rclone`. Sin apps ni nube de TP-Link.

## Estado

En uso con tres cámaras (Sala, Entrada y Sanaderm; todas con la misma cuenta de
cámara). Dos servicios de usuario instalados con `systemctl --user link` +
`enable --now`, que arrancan con la sesión:

- `motion-recorder`: buffer, detector, clips, subida y retención
  (`motion_recorder.py`).
- `motion-recorder-panel`: panel web en `127.0.0.1:8790` (`panel.py`,
  `panel_web/`). `./panel.py --url` da la URL con el token.

Techo (TC80 solar) queda fuera: no tiene RTSP y verla de forma continua agotaría
su batería. Falta calibrar con un día real y de noche (revisar el resumen de
eventos del panel o `journalctl --user -u motion-recorder | grep movimiento`) y la
prueba con persiana o sombra. **Después, seguir la hoja de ruta de `PLAN.md`**
(cifrado con `rclone crypt` ya implementado y activable desde el panel; queda la
mini PC).

Archivos y rutas:
- Config: `~/.config/motion-recorder/recorder.conf` (600) y `panel.token` (600).
- Buffer, estado en vivo y entradas `ffconcat` (con la URL RTSP): en
  `$XDG_RUNTIME_DIR/motion-recorder/` (tmpfs, carpetas 700).
- Cola de clips: `~/.local/share/motion-recorder/clips`.
- Pruebas: `python3 -m unittest discover -s tests` (solo biblioteca estándar;
  usan carpetas locales en lugar de Drive y no necesitan cámaras).

La contraseña RTSP no aparece en la línea de comando de `ffmpeg`: la URL va en un
archivo `ffconcat` (600) en `$XDG_RUNTIME_DIR/motion-recorder/.entradas/`.

Al mostrar la salida de `systemctl status`, `ps` o `ffmpeg`, enmascarar siempre la
URL RTSP (`sed -E 's#(rtsp://[^:/@ ]+:)[^@ ]+@#\1***@#g'`).

## Decisiones ya tomadas

- Configuración propia en `~/.config/motion-recorder/recorder.conf`
  (chmod 600), independiente de cualquier otro proyecto.
- Alcance: empezó con Sala (Tapo C200, sin SD ni Tapo Care); hoy son tres
  cámaras. Debe poder pasar a una mini PC sin rehacer nada.
- Detección por software sobre `stream2` (baja resolución). Más adelante se
  puede evaluar usar eventos de la cámara (ONVIF o pytapo).
- Clips con audio. El audio G.711 de la C200 no cabe en MP4 ni en MPEG-TS (se
  pierde): el buffer ya lo pasa a AAC y el video se copia sin recodificar. El micrófono debe estar activo en la app Tapo.
- Retención de 7 días en Drive (plan de 200 GB).
- Corre primero en la PC del usuario (KDE) y luego quizá en una mini PC.

## Convenciones

- Todo en español: comentarios, mensajes, documentación y commits.
- Bash o Python usando solo la biblioteca estándar. `ffmpeg` y `rclone` son
  programas externos.
- Configuración fuera del repo. Nunca escribir ni imprimir credenciales en
  archivos, logs ni mensajes. No ejecutar el config con `source`; usar un
  parser seguro.
- Servicio systemd de usuario con reinicio automático.
- Avisos con `notify-send` y también por stderr (el servicio corre sin terminal).
- No reintentar la autenticación RTSP sin pausas: la cámara se bloquea tras
  varios fallos.
- No hacer push ni instalar cosas sin pedirlo.
- Panel: solo `127.0.0.1`; nunca devolver credenciales; el borrado de clips es
  **uno por uno** (decisión del usuario) y va a la papelera de Drive. No probar el
  panel en un puerto sin comprobar antes que lo escucha nuestro proceso.
- Cifrado: debe poder activarse y desactivarse a discreción (decisión del
  usuario). Nunca subir en claro lo que debía ir cifrado; listar y limpiar siempre
  los dos destinos.
- Ramas: la principal es `master` (decisión del usuario, no usar `main`). Para
  pruebas grandes, trabajar en una rama aparte y fusionar solo si funciona.

## Datos técnicos útiles

- La C200 da RTSP en `stream1` (1080p) y `stream2` (baja resolución).
- El client ID compartido de rclone se retira durante 2026: hay que crear un
  client ID propio en Google Cloud. En un equipo sin navegador se autoriza con
  `rclone authorize` desde otra máquina. Preferir el scope `drive.file`.
