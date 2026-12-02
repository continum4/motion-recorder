# Política de privacidad de motion-recorder

Última actualización: 2 de diciembre de 2026.

motion-recorder es un programa de código abierto que cada usuario ejecuta en su
propio equipo. No existe ningún servidor ni servicio del desarrollador que
reciba datos de los usuarios.

## Qué datos se manejan
- **Video y audio de las cámaras del propio usuario.** El programa se conecta
  por la red local a las cámaras que el usuario configura y guarda clips cuando
  detecta movimiento.
- **Credenciales de la cámara y token de acceso a Google Drive.** Se guardan
  solo en el equipo del usuario (archivo de configuración del programa y de
  `rclone`, con permisos restringidos).

## Cómo se usan los datos de Google
El programa usa la API de Google Drive, mediante `rclone`, con el permiso
`https://www.googleapis.com/auth/drive.file`. Con él solo puede crear, leer y
borrar los archivos que la propia aplicación creó en el Drive del usuario. Se
usa únicamente para:
- subir los clips de movimiento a una carpeta del Drive del usuario, y
- borrar de esa carpeta los clips con más de los días de retención que el
  usuario configuró.

## Con quién se comparten
Con nadie. Los datos no se envían al desarrollador ni a terceros, no se venden,
no se usan para publicidad ni para entrenar modelos, y el programa no incluye
analítica ni telemetría. Los clips viajan solo entre el equipo del usuario y su
propio Google Drive.

El uso de la información recibida de las API de Google cumple con la
[Política de datos de usuario de los servicios API de Google](https://developers.google.com/terms/api-services-user-data-policy),
incluidos los requisitos de uso limitado.

## Control y eliminación
El usuario puede revocar el acceso en <https://myaccount.google.com/permissions>
y borrar en cualquier momento los clips de su Drive y los archivos locales del
programa. Al borrar la configuración de `rclone` se elimina el token guardado.

## Contacto
Abre una incidencia en <https://github.com/continum4/motion-recorder/issues>.

---

## Summary (English)
motion-recorder is open-source software that runs on the user's own computer.
It records motion clips from the user's own cameras and uploads them to the
user's own Google Drive using the `drive.file` scope, so it can only access
files it created. No data is sent to the developer or any third party, and
there is no analytics or telemetry. Use of information received from Google
APIs adheres to the Google API Services User Data Policy, including the Limited
Use requirements. Revoke access at https://myaccount.google.com/permissions.
