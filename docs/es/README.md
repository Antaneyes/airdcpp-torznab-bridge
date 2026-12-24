# AirDC++ Torznab Bridge v2

Puente compatible con Torznab y con el subconjunto de la API de qBittorrent utilizado por Radarr y Sonarr. Permite buscar contenido en hubs de AirDC++, iniciar descargas y seguirlas desde Arr.

> Usa este bridge únicamente dentro de una red de confianza y no lo expongas directamente a Internet.

**[Guía RSS Virtual](RSS.md)** · **[Actualización desde v1](UPGRADING.md)** · **[Registro de cambios](../../CHANGELOG.md)** · **[README internacional](../../README.md)**

## Funciones principales

- Búsquedas Torznab de películas, episodios y temporadas (y álbumes para Lidarr con `MUSIC_ENABLED=true`).
- **RSS Virtual Torznab** opcional (`RSS_ENABLED=true`) sincronizado con los pendientes de Radarr/Sonarr/Lidarr (o en modo pasivo *Zero-Config*) con presupuesto horario/diario persistente, backoff y caché de carpetas.
- Coincidencia estricta de título, año e IDs externos (`tmdb`/`tvdb`/`imdb`) con metadatos de TMDB, TVMaze y SkyHook (Sonarr).
- Normalización de títulos Torznab para Radarr/Sonarr (títulos canónicos de series, `T1`/`Temporada 1` → `S01`, calidades e idioma) conservando el nombre original para descargar en AirDC++.
- Detección de español, inglés, dual y multi sin inventar idiomas ausentes.
- Detección profunda y saneado de temporadas en subcarpetas o carpetas mezcladas mediante descargas selectivas.
- Fechas, tamaños y disponibilidad procedentes de AirDC++.
- Cliente compatible con qBittorrent para seguimiento e importación en Arr.
- Categorías configurables para varias instancias 1080p/4K.
- Persistencia SQLite, importación automática de v1, caché y límite de búsquedas al hub.
- Enlaces opcionales desde los resultados de Arr hasta la carpeta de AirDC++.

## Requisitos

- AirDC++ Web Client en funcionamiento y accesible desde el bridge.
- Docker Engine y Docker Compose v2.
- Radarr y/o Sonarr con acceso a la dirección del bridge.
- Una API key de TMDB es opcional, pero recomendable para títulos traducidos y alternativos.

El usuario de AirDC++ debe poder consultar hubs, buscar, abrir listas de archivos, administrar la cola e iniciar descargas.

## Instalación rápida

Descarga `docker-compose.yml` y `.env.example`:

```bash
cp .env.example .env
# Edita .env y sustituye todos los valores change-me.
docker compose up -d
docker compose ps
curl http://localhost:8001/health/ready
```

La imagen predeterminada es `ghcr.io/antaneyes/airdcpp-torznab-bridge:latest`. Para fijar la versión usa `BRIDGE_IMAGE_TAG=2.2.4`.

Si AirDC++ está en otro contenedor de la misma red Docker, usa `AIRDCPP_URL=http://airdcpp:5600` y conecta el bridge a esa red. Si AirDC++ publica el puerto 5600 en el host, usa `http://host.docker.internal:5600` con el `extra_hosts` incluido.

## Radarr y Sonarr

Indexador **Torznab**:

- URL: `http://host-del-bridge:8001/torznab`.
- API key: el valor de `BRIDGE_API_KEY`.
- Categoría: películas/`2000` en Radarr y televisión/`5000` en Sonarr.

Cliente de descarga **qBittorrent**:

- Host y puerto: dirección del bridge y `8001`.
- Usuario y contraseña: `BRIDGE_USERNAME` y `BRIDGE_PASSWORD`.
- Categoría: `radarr` o `sonarr`; debe figurar en `DOWNLOAD_CATEGORIES`.
- Desactiva la descarga secuencial y la prioridad de primera/última pieza.

## Lidarr (opcional, `MUSIC_ENABLED=true`)

La música está desactivada por defecto. Al activarla, las caps anuncian `music-search` (`q,artist,album`) y las categorías de audio `3000`, `3010` y `3040`.

- Indexador **Torznab** con la misma URL y API key, categorías Audio / `3000`, `3010`, `3040`.
- Cliente **qBittorrent** con la categoría `lidarr`, que debe figurar en `DOWNLOAD_CATEGORIES`.

Cómo se buscan y se nombran los resultados:

- Solo se buscan carpetas (un álbum es una carpeta): primero `artista álbum` y luego `álbum` si el título no es demasiado genérico.
- El álbum debe estar en el nombre de la carpeta como palabras completas (`Ten` no acepta `Ten Summoner's Tales`; en `Metallica - Load` el álbum es `Load`). El artista, en el nombre o en una carpeta superior (`/Música/Artista/1991 - Álbum/`). Se descartan vídeos, discografías (si se pidió un álbum) y carpetas de menos de 5 MB.
- Si el nombre no declara el códec, el bridge abre la lista parcial de esa carpeta (hasta `MUSIC_INSPECT_MAX` carpetas) para contar pistas y detectar el códec dominante.
- Cada resultado recibe un nombre que Lidarr entiende: `/Música/Metallica/1991 - Metallica/` pasa a `Metallica - Metallica (1991) [FLAC]`. Se descarga la carpeta exacta del usuario que la comparte.
- Las listas de AirDC++ no incluyen la tasa de bits: una carpeta de MP3 se etiqueta `[MP3]` y Lidarr la marca con calidad *Unknown* salvo que el nombre indique la tasa (`320`, `V0`...). FLAC y otros formatos sin pérdida se reconocen.

Entre contenedores de la misma red puedes usar `airdcpp-bridge:8000`. Configura `PUBLIC_URL` con una dirección que Arr pueda usar para obtener el resultado.

Si `SAVE_PATH` no coincide con la ruta visible en Arr, crea un Remote Path Mapping. El host debe coincidir exactamente con el cliente de descarga, la ruta remota será `SAVE_PATH` y la local será el montaje equivalente dentro de Arr.

## RSS Virtual (opcional, `RSS_ENABLED=true`)

Desactivado por defecto. Al activarlo, un proceso en segundo plano revisa muy despacio tus títulos pendientes de Radarr/Sonarr/Lidarr (o recuerda automáticamente búsquedas sin descarga en modo pasivo si `RSS_ARR_INSTANCES` está vacío) y publica los hallazgos en el feed Torznab estándar para que `*arr` los capture automáticamente en su **RSS Sync** nativo.

- Seguro para hubs privados: presupuesto persistente (`6/h`, `60/día` por defecto), jitter aleatorio, backoff exponencial, prioridad a búsquedas interactivas, espera de estreno (`12 h` por defecto para priorizar Prowlarr) y caché persistente de carpetas de series.
- Consulta la guía completa en **[docs/es/RSS.md](RSS.md)** para ver todos los modos, ejemplos de `.env`, variables y endpoints.

## Variables importantes

- `AIRDCPP_URL`, `AIRDCPP_USER`, `AIRDCPP_PASS`: conexión con AirDC++.
- `BRIDGE_API_KEY`: autenticación Torznab y de enlaces.
- `BRIDGE_USERNAME`, `BRIDGE_PASSWORD`: autenticación del cliente qBittorrent.
- `TMDB_API_KEY`: títulos alternativos y traducidos.
- `SAVE_PATH`: ruta anunciada a Arr.
- `DOWNLOAD_CATEGORIES`: categorías aceptadas, separadas por comas.
- `PUBLIC_URL`: URL del bridge usada en enlaces de descarga.
- `AIRDCPP_WEB_URL`: activa enlaces navegables a carpetas de AirDC++.
- `COMPLETED_SEEDING`: con `false` (predeterminado) las descargas terminadas se anuncian como `pausedUP` con el ratio alcanzado, y Arr puede **moverlas** y retirarlas; con `true`, como `uploading`, y Arr copia o crea enlaces duros y las deja en AirDC++ (siguen compartidas).
- `MUSIC_ENABLED`, `MUSIC_INSPECT_MAX`: búsquedas de álbumes para Lidarr (desactivadas por defecto).
- `RSS_ENABLED`, `RSS_ARR_INSTANCES`, `RSS_*`: RSS Virtual en segundo plano (desactivado por defecto; detalle completo en [docs/es/RSS.md](RSS.md)).
- `ALLOW_FILE_DELETE`: permite borrar datos solo cuando Arr lo solicita expresamente; predeterminado `false`.
- `ALLOW_INSECURE`: desactiva la autenticación; úsalo solo para pruebas en redes aisladas.

Todas las variables avanzadas, sus valores predeterminados y los ajustes de caché/búsqueda aparecen en [el README principal](../../README.md#configuration) y en `.env.example`.

## Diagnóstico

- `/health/live`: comprueba el proceso del bridge.
- `/health/ready`: comprueba también la conexión con AirDC++.
- `/health/rss`: estado en tiempo real del RSS Virtual y consumo de presupuesto (sin exponer URLs ni claves).
- La prueba vacía de un indexador devuelve un elemento marcado como validación. No es contenido descargable.
- Una primera búsqueda puede tardar varios segundos; las repetidas suelen salir de caché.
- Consulta los logs con `docker compose logs -f --tail=200`.

Consulta [SECURITY.md](../../SECURITY.md) antes de permitir acceso fuera de tu LAN.

Para actualizar a una nueva versión:

```bash
docker compose pull
docker compose up -d
curl http://localhost:8001/health/ready
```

Haz una copia del volumen antes de actualizar y fija `BRIDGE_IMAGE_TAG` a una versión numerada si no quieres actualizaciones automáticas.
