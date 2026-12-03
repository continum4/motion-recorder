# motion-recorder

Graba clips de video (con audio) cuando una cámara Tapo detecta movimiento y
los sube a Google Drive con `rclone`. No usa la app ni la nube de TP-Link.

**Estado: Tasks 1 a 7 hechas (config, `--check`, buffer circular, detector, clips, subida, retención y servicio systemd); el resto está planificado.** Ver `PLAN.md` para el diseño y las
tareas, y `AGENTS.md` para el contexto de trabajo.

## Por qué existe

La cámara de Sala (Tapo C200) no tiene tarjeta SD (las anteriores se dañaron)
ni Tapo Care. Este servicio guarda los eventos de movimiento en Drive
(plan de 200 GB, retención de 7 días).


## Requisitos previstos

- `ffmpeg`
- `rclone` (con un remoto de Google Drive y client ID propio)
- `python3` (solo biblioteca estándar)
- systemd de usuario

## Configuración

Vive fuera del repositorio, en `~/.config/motion-recorder/recorder.conf`
(`chmod 600`). Ver `recorder.conf.example`.

## Uso
- `./motion_recorder.py --check`: valida la configuración, `ffmpeg`, `rclone`,
  la respuesta RTSP de cada cámara y el acceso al remoto de Drive.
- `./motion_recorder.py`: buffer, detector, armado de clips y subida.
- `./motion_recorder.py --status`: espacio usado en Drive, clips vencidos y cola local.
- `./motion_recorder.py --retention [--dry-run]`: aplica la retención ahora;
  con `--dry-run` solo muestra qué se borraría.
- `./motion_recorder.py --debug`: solo el detector, imprime el nivel de
  movimiento de cada frame para calibrar `MOTION_THRESHOLD`.

Los clips se arman en `CLIPS_DIR` y se suben a
`RCLONE_REMOTE/<cámara>/AAAA-MM-DD/`. El clip local se borra solo cuando
`rclone` confirma la subida. Si no hay red o falla la autenticación, el clip
queda en la cola y se reintenta con espera creciente. `RCLONE_REMOTE` debe
apuntar a una carpeta concreta (`gdrive:MotionRecorder`), nunca a la raíz.

**Retención.** Una vez al día el servicio borra de Drive los clips `.mp4` con
más de `RETENTION_DAYS` días y las carpetas que queden vacías. El borrado es
definitivo (no pasa por la papelera) para liberar espacio. Solo toca `.mp4`
dentro de `RCLONE_REMOTE`. **Tope local:** si la cola de clips sin subir supera
`LOCAL_QUEUE_MAX_MB`, se borran los más viejos y se avisa, para no llenar el
disco.


## Instalar como servicio (systemd de usuario)
```
systemctl --user link ~/Projects/motion-recorder/systemd/motion-recorder.service
systemctl --user enable --now motion-recorder
systemctl --user status motion-recorder
journalctl --user -u motion-recorder -f      # logs (sin contraseñas)
```
La unidad usa `%h/Projects/motion-recorder/motion_recorder.py`; si clonaste el
repositorio en otra ruta, edita `ExecStart`. Reinicia solo si el proceso falla
(`Restart=on-failure`). Si se agotan los intentos de autenticación con la cámara
el programa termina sin error y no se reinicia, para no bloquearla. Para que
arranque sin abrir sesión (mini PC): `loginctl enable-linger $USER`.

**Límite conocido:** mientras corre, la contraseña de la cámara es visible en la
línea de comando de `ffmpeg` (`ps`, `systemctl status`) para los usuarios del
equipo. Al compartir la salida de esos comandos, enmascárala.

Notificaciones opcionales en `recorder.conf`: `NOTIFY_UPLOAD=1` avisa de cada
clip subido y `NO_CLIPS_ALERT_HOURS=24` avisa si una cámara pasa ese tiempo sin
generar clips.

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
   (`motion:MotionRecorder`).
5. En una máquina sin navegador, ejecuta `rclone authorize "drive" "<token>"`
   desde otra máquina y pega el resultado.
6. Comprueba con `./motion_recorder.py --check`.

## Licencia

MIT. Ver `LICENSE`.
