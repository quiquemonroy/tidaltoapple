# tidaltoapple

Sincronización automatizada entre **Tidal** y **Apple Music** diseñada para ejecutarse en una Raspberry Pi (o cualquier entorno Linux/macOS) con tolerancia a fallos de red, caché local persistente y alertas por correo electrónico.

## Qué sincroniza y en qué orden

1. **Playlists (`Tidal -> Apple Music`):** crea las playlists nuevas en Apple Music, añade las canciones faltantes (evitando duplicados mediante comprobación cruzada por `ISRC`, `catalogId` y título/artista normalizados) y elimina en Apple Music las playlists borradas en Tidal.
2. **Álbumes (`Tidal <-> Apple Music`):** sincronización bidireccional mediante `UPC` y búsqueda por metadatos.
3. **Canciones favoritas (`Tidal <-> Apple Music`):** sincronización bidireccional mediante `ISRC` y búsqueda por metadatos.

## Modos de ejecución

* **Modo incremental (por defecto, de lunes a sábado):**
  * **Playlists:** comprueba la fecha `last_updated` en Tidal y omite las que no hayan cambiado desde la última ejecución.
  * **Álbumes y canciones:** consulta únicamente los elementos añadidos recientemente en Tidal (ordenados por fecha descendente) y en Apple Music (`/v1/me/library/recently-added`), cruzándolos con la caché local.
* **Modo completo (automático los domingos o con `--full`):**
  * Pagina la biblioteca completa de Tidal y Apple Music para asegurar que no quede ningún elemento descolgado.

## Uso

### Ejecución manual (incremental)

```bash
/home/quique/tidaltoapple/venv/bin/python /home/quique/tidaltoapple/sync_tidal_am.py
```

### Ejecución manual forzada en modo completo

```bash
/home/quique/tidaltoapple/venv/bin/python /home/quique/tidaltoapple/sync_tidal_am.py --full
```

### Ejecución en segundo plano y seguimiento del log

```bash
nohup /home/quique/tidaltoapple/venv/bin/python /home/quique/tidaltoapple/sync_tidal_am.py > ~/tidaltoapple/ultima_sync.log 2>&1 &
tail -f ~/tidaltoapple/ultima_sync.log
```

## Características técnicas

* **Caché local atómica (`match_cache.json`):** almacena equivalencias entre plataformas, metadatos, elementos conocidos y fechas `last_updated` de playlists. Se guarda de forma progresiva y atómica (`.tmp` → reemplazo) tras cada playlist, cada 25 álbumes y cada 50 canciones para evitar pérdida de progreso o corrupción si se interrumpe el proceso.
* **Progreso en tiempo real:** vuelca el estado en el log conforme avanza cada bloque (`flush=True`).
* **Extracción dinámica del `AM_BEARER_TOKEN`:** obtiene el token público de Apple Music automáticamente sin necesidad de actualizarlo a mano.
* **Resiliencia y alertas por correo (Gmail SMTP):** reintenta ante errores `429`, `5xx` y *timeouts*, aísla elementos problemáticos sin detener la ejecución y envía un aviso por email si caduca el `AM_USER_TOKEN` (`401`/`403`), ocurre un error crítico o se supera `ERROR_EMAIL_THRESHOLD`.