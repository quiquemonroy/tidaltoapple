# tidaltoapple

Script en Python para sincronizar bibliotecas musicales entre **Tidal** y **Apple Music** de forma gratuita y desatendida (pensado para ejecutarse mediante `cron` en una Raspberry Pi o servidor ligero).

## Qué sincroniza

* **Playlists (`Tidal -> Apple Music`):** crea las listas que falten en Apple Music, añade canciones nuevas por código **ISRC** y elimina en Apple Music las playlists editables que ya no existan en Tidal.
* **Canciones favoritas (`Tidal <-> Apple Music`):** sincronización bidireccional aditiva por **ISRC** (con búsqueda de respaldo por título y artista hacia Tidal).
* **Álbumes (`Tidal <-> Apple Music`):** sincronización bidireccional aditiva por **UPC** (con búsqueda de respaldo hacia Tidal).

## Características técnicas

* **Caché local (`match_cache.json`):** guarda las equivalencias ya resueltas para que las ejecuciones diarias tarden pocos segundos y reduzcan las peticiones a las APIs.
* **Obtención automática del Bearer Token:** extrae `AM_BEARER_TOKEN` directamente desde `music.apple.com` en cada ejecución (con respaldo desde `.env` si falla).
* **Tolerancia a errores:** gestiona límites de peticiones (`429`), fallos de red, *timeouts* y errores `400`/`404`/`5xx`. Si falla un lote al añadir música, reintenta y procesa elemento a elemento omitiendo solo los problemáticos para no detener la sincronización.
* **Avisos por correo electrónico (Gmail SMTP):**
  * Si el token de usuario de Apple Music caduca (`401` o `403`), detiene la ejecución y envía un aviso.
  * Si al finalizar se acumulan tantos errores como indique `ERROR_EMAIL_THRESHOLD` (por defecto `5`), envía un resumen con estadísticas y el detalle de los fallos.
  * Si ocurre un error crítico inesperado, envía una notificación.

## Requisitos

* Python 3.9 o superior.
* Cuenta activa de Tidal y Apple Music.
* Contraseña de aplicación de Google (opcional, solo para recibir avisos por email).

## Instalación

```bash
git clone [https://github.com/quiquemonroy/tidaltoapple.git](https://github.com/quiquemonroy/tidaltoapple.git)
cd tidaltoapple
python3 -m venv venv
venv/bin/pip install -r requirements.txt
```

## Configuración

Crea un archivo `.env` en la raíz del proyecto:

```env
AM_USER_TOKEN=tu_media_user_token
STOREFRONT=es

# Opcional (respaldo si falla la extracción automática)
AM_BEARER_TOKEN=tu_bearer_token

# Opcional (avisos y resúmenes por email)
SMTP_EMAIL=tu_correo@gmail.com
SMTP_APP_PASSWORD=xxxx xxxx xxxx xxxx
ALERT_TO_EMAIL=tu_correo@gmail.com
ERROR_EMAIL_THRESHOLD=5
```

### Cómo obtener `AM_USER_TOKEN`

1. Inicia sesión en [music.apple.com](https://music.apple.com) desde el navegador.
2. Abre las herramientas de desarrollador (`F12` o `Cmd + Option + I`) y entra en la pestaña **Network / Red**.
3. Filtra por `amp-api.music.apple.com` y haz clic en cualquiera de tus playlists.
4. Selecciona una petición con estado `200` y tipo `fetch`.
5. En **Headers > Request Headers**, copia el valor completo de `media-user-token` (o `music-user-token`) y pégalo en `AM_USER_TOKEN` dentro del archivo `.env`.

## Uso

### Primera ejecución (autorización de Tidal)

```bash
./venv/bin/python sync_tidal_am.py
```

La primera vez mostrará un enlace de Tidal (`https://link.tidal.com/...`) para autorizar el dispositivo desde el navegador. Una vez aceptado, la sesión quedará guardada en `tidal_session.json`.

### Ejecución automática diaria (cron)

Para ejecutar el script todos los días a las 4:00 AM con baja prioridad de CPU:

```cron
0 4 * * * nice -n 19 /ruta/a/tidaltoapple/venv/bin/python /ruta/a/tidaltoapple/sync_tidal_am.py > /ruta/a/tidaltoapple/ultima_sync.log 2>&1
```

## Archivos locales ignorados por Git

* `.env`: credenciales y tokens.
* `tidal_session.json`: sesión OAuth de Tidal.
* `match_cache.json`: caché de equivalencias entre plataformas.
* `*.log`: registro de la última ejecución.
