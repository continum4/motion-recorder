# Contexto para agentes: motion-recorder

Lee esto primero. El diseño completo y las tareas están en `PLAN.md`.

## Propósito

Servicio que graba clips con audio cuando hay movimiento en una cámara Tapo y
los sube a Google Drive con `rclone`. Sin apps ni nube de TP-Link.

## Estado

Tasks 1 a 7 hechas y en uso con tres cámaras (Sala, Entrada y Sanaderm; todas
con la misma cuenta de cámara). El servicio de usuario `motion-recorder` está
instalado (`systemctl --user link` + `enable --now`) y arranca solo con la sesión.
Techo (cámara exterior solar) queda fuera: verla de forma continua agotaría su
batería. Falta de la Task 8: calibrar con un día real y de noche (revisar
`journalctl --user -u motion-recorder | grep movimiento`) y la prueba con
persiana o sombra. **Después, seguir la hoja de ruta de `PLAN.md`.**

La contraseña RTSP ya no aparece en la línea de comando de `ffmpeg`: la URL va en
un archivo `ffconcat` (600) en `$XDG_RUNTIME_DIR/motion-recorder/.entradas/`.

Al mostrar la salida de `systemctl status` o `ps`, enmascarar siempre la URL
RTSP (`sed -E 's#(rtsp://[^:/@ ]+:)[^@ ]+@#\1***@#g'`).

## Decisiones ya tomadas

- Configuración propia en `~/.config/motion-recorder/recorder.conf`
  (chmod 600), independiente de cualquier otro proyecto.
- Alcance inicial: solo la cámara Sala (Tapo C200, sin SD ni Tapo Care).
  Debe poder extenderse a las 4 cámaras y a una mini PC sin rehacer nada.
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

## Datos técnicos útiles

- La C200 da RTSP en `stream1` (1080p) y `stream2` (baja resolución).
- El client ID compartido de rclone se retira durante 2026: hay que crear un
  client ID propio en Google Cloud. En un equipo sin navegador se autoriza con
  `rclone authorize` desde otra máquina. Preferir el scope `drive.file`.
