# motion-recorder

Graba clips de video (con audio) cuando una cámara Tapo detecta movimiento y
los sube a Google Drive con `rclone`. No usa la app ni la nube de TP-Link.

**Estado: Tasks 1 a 4 hechas (config, `--check`, buffer circular, detector y clips locales); el resto está planificado.** Ver `PLAN.md` para el diseño y las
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

## Licencia

MIT. Ver `LICENSE`.
