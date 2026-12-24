# RSS Virtual (Torznab RSS sobre AirDC++)

> **Activación opcional (`RSS_ENABLED=false` por defecto).** Si no lo activas, el bridge funciona exactamente igual que siempre (solo búsquedas bajo demanda).

## ¿Por qué existe el RSS Virtual?

Radarr, Sonarr y Lidarr automatizan las descargas nuevas consultando periódicamente el feed RSS de cada indexador (**RSS Sync**, cada ~15–60 minutos) para ver qué ha salido nuevo sin buscar título por título.

En Direct Connect / AirDC++ **no existe un feed global de novedades** (los hubs no tienen un endpoint de «últimas subidas» y las búsquedas genéricas están capadas por peer o prohibidas por los operadores).

El **RSS Virtual** resuelve esto de forma respetuosa con el hub:

1. Mantiene una **lista de objetivos pendientes** (*watchlist*) obtenida de tus instancias `*arr` (o recordada automáticamente de tus búsquedas).
2. Un proceso en segundo plano revisa **un solo objetivo cada vez**, muy despacio, respetando un **presupuesto estricto por hora y por día**, con esperas aleatorias (*jitter*), backoff exponencial y cediendo siempre el paso a las búsquedas interactivas.
3. Cuando aparece algo nuevo en el hub, el bridge lo guarda en SQLite con la fecha de descubrimiento como `<pubDate>` y lo expone en el feed Torznab estándar (`/torznab?t=movie`, `t=tvsearch`, `t=music`).
4. En el siguiente **RSS Sync** nativo de Radarr/Sonarr/Lidarr, `*arr` lo recoge, aplica sus perfiles de calidad, idiomas, Custom Formats y blocklist, y lanza la descarga automática en AirDC++.

---

## Modos de funcionamiento

### 1. Modo sincronizado con `*arr` (recomendado)

Configuras `RSS_ARR_INSTANCES` con tus instancias de Radarr, Sonarr y/o Lidarr. El bridge consulta periódicamente sus listas *Wanted / Missing* y mantiene la watchlist siempre al día:

- **Deduplicación entre instancias**: si una misma película falta en `radarr` (1080p) y en `radarr4k` (4K), solo se busca **una vez** en el hub.
- **Limpieza automática**: en cuanto un título se descarga e importa desde **cualquier** indexador (Prowlarr, búsqueda manual o AirDC++), desaparece de la watchlist en el siguiente sync. Además, omite automáticamente los títulos que ya están descargándose activamente (sin avisos) en la cola de `*arr`.
- **Protección ante caídas temporales**: si tienes varias instancias del mismo tipo (p. ej. `radarr` y `radarr4k`) y una está reiniciándose, el bridge **no borra** los objetivos de la que falló hasta que todas vuelvan a responder.
- **Películas sin estrenar o solo en cines**:
  - Las películas `announced` / `tba` o aún no disponibles se omiten.
  - Las películas solo en cines con fecha digital/física futura conocida esperan automáticamente hasta esa fecha.
  - Las películas solo en cines sin fecha digital conocida pasan a prioridad baja y cadencia lenta (4–7 días), y se reactivan automáticamente con cadencia rápida en cuanto `*arr` detecta su estreno digital.
- **Series inteligentes (temporadas completas vs. en emisión)**:
  - Si una temporada ya terminó de emitirse y faltan ≥ 3 episodios, se agrupa en **1 sola búsqueda de pack de temporada** en vez de buscar capítulo por capítulo.
  - Si la temporada sigue en emisión (menos de 8 faltantes, o tiene `nextAiring` / último episodio emitido hace menos de 14 días en una serie `continuing`), se buscan los episodios emitidos uno a uno para pillarlos en cuanto salgan.
  - Las temporadas de especiales (`S00`) nunca se agrupan como pack.

### 2. Modo pasivo (*Zero-Config*)

Si activas `RSS_ENABLED=true` pero dejas `RSS_ARR_INSTANCES` vacío (o solo configuras algunas apps, p. ej. Radarr sí y Sonarr no):

- Para los tipos de medio sin instancia `*arr` configurada, el bridge **recuerda automáticamente** las búsquedas que lance `*arr` y las reintenta en segundo plano pasado un mínimo de 1 hora.
- Evita duplicados cuando `*arr` lanza búsqueda por ID seguida al instante de fallback por texto.
- En cuanto `*arr` inicia la descarga de un resultado (tanto desde el RSS como desde una búsqueda interactiva), elimina la entrada pasiva de la watchlist.
- Las entradas pasivas caducan automáticamente tras `RSS_WATCHLIST_TTL_DAYS` días (30 por defecto) y tienen un tope blando de 500 entradas (descartando las más antiguas si se supera) para evitar crecimiento descontrolado.

> Ambos modos pueden convivir: por ejemplo, puedes sincronizar `radarr` y `sonarr` por API y dejar `lidarr` en modo pasivo.

---

## Seguridad para hubs privados

El RSS Virtual está diseñado para **no parecer nunca un bot ni generar ruido en el hub**:

| Mecanismo | Qué hace |
| --- | --- |
| **Presupuesto persistente** | Limita el máximo de búsquedas por hora (`RSS_MAX_SEARCHES_PER_HOUR`, por defecto `6`) y por día (`RSS_MAX_SEARCHES_PER_DAY`, por defecto `60`). El contador se guarda en SQLite y **sobrevive a reinicios del contenedor**. |
| **Prioridad a búsquedas interactivas** | Si lanzas una búsqueda manual o automática desde `*arr`, el worker RSS cede el paso durante 45 segundos y además comparte el semáforo global `AIRDCPP_MAX_ACTIVE_SEARCHES`. |
| **Comprobación de hub conectado** | Si AirDC++ no tiene ningún hub conectado, no lanza búsquedas ni consume presupuesto. |
| **Jitter aleatorio** | Tanto el intervalo entre revisiones (`0.85x–1.25x`) como los plazos de backoff (`0.85x–1.15x`) llevan variación aleatoria para no generar patrones periódicos fijos. |
| **Backoff exponencial** | Estrenos recientes (< 7 días, ≤ 4 intentos): cada **4 h** → primer mes (< 30 días, ≤ 8 intentos): cada **18 h** → antiguos (≤ 14 intentos): cada **4 días** → backlog largo: cada **7 días**. Tras un hallazgo nuevo, espera **24 h** para dar margen a `*arr` a descargarlo e importarlo. |
| **Margen para otros indexadores** | `RSS_MIN_MISSING_AGE_HOURS` (por defecto `12 h`) espera tras el estreno/emisión antes de buscar en AirDC++, dando prioridad a Prowlarr u otros indexadores habituales. |
| **Caché persistente de carpetas de series** | Guarda en SQLite `(tamaño, archivos, subcarpetas)` de las carpetas de series ya inspeccionadas. Si un peer no ha cambiado esa carpeta, **no vuelve a abrir su lista parcial** (TTL 30 días; 24 h en carpetas reportadas con 0 B). Además limita la inspección en segundo plano a `RSS_SEASON_INSPECT_MAX` carpetas (por defecto `3`). |
| **Curado y deduplicación del feed** | Máximo **8 resultados** por objetivo en el feed RSS, equilibrando calidades (`2160p`, `1080p` y otras), tipos de fuente (`Remux`, `BluRay`, `WEB-DL`, `mHD`) e idiomas (round-robin para que un idioma o calidad no desplace a otros) y deduplicando copias idénticas compartidas por distintos peers. Si el peer original de una carpeta cae y otro peer comparte la misma, actualiza el origen silenciosamente sin duplicar el ítem RSS. |
| **Rotación de variantes sin tráfico extra** | En revisiones alternas (`par`/`impar`), rota al siguiente bloque de variantes (p. ej. `S07E05` en una revisión y `7x05` en la siguiente, o variantes sin año) cubriendo todos los formatos del hub sin gastar consultas extra por revisión. |
| **Planificador sin inanición** | Los objetivos nunca revisados van primero por fecha de estreno; las revisiones posteriores siguen orden justo por vencimiento (`next_check_at`) para que el backoff priorice estrenos sin dejar nunca colgado el backlog antiguo. |

---

## Configuración paso a paso

### Paso 1. Variables en `.env`

Añade o edita estas variables en tu `.env` y reinicia el contenedor (`docker compose up -d`):

#### Ejemplo 1: Recomendado (sincronizado con tus `*arr`)

```env
RSS_ENABLED=true
RSS_ARR_INSTANCES=radarr|http://192.168.1.10:7878|API_KEY_RADARR,sonarr|http://192.168.1.10:8989|API_KEY_SONARR

# Valores por defecto seguros (puedes omitirlos si no quieres cambiarlos)
RSS_SEARCH_INTERVAL=600
RSS_MAX_SEARCHES_PER_HOUR=6
RSS_MAX_SEARCHES_PER_DAY=60
RSS_MAX_VARIANTS=2
RSS_SEASON_INSPECT_MAX=3
RSS_MIN_MISSING_AGE_HOURS=12
RSS_RETENTION_DAYS=14
RSS_SYNC_INTERVAL=1800
RSS_INCLUDE_CUTOFF=false
```

#### Ejemplo 2: Multi-instancia (1080p + 4K + Lidarr)

```env
MUSIC_ENABLED=true
DOWNLOAD_CATEGORIES=radarr,radarr4k,sonarr,sonarr4k,lidarr

RSS_ENABLED=true
RSS_ARR_INSTANCES=radarr|http://192.168.1.10:7878|KEY1,radarr4k|http://192.168.1.10:7879|KEY2,sonarr|http://192.168.1.10:8989|KEY3,sonarr4k|http://192.168.1.10:8990|KEY4,lidarr|http://192.168.1.10:8686|KEY5
```

> También se acepta formato **JSON** en `RSS_ARR_INSTANCES`:
> ```env
> RSS_ARR_INSTANCES=[{"name":"radarr","url":"http://192.168.1.10:7878","api_key":"KEY1"},{"name":"sonarr","url":"http://192.168.1.10:8989","api_key":"KEY2"}]
> ```
> El tipo de app se deduce por el prefijo del nombre: `radarr*`, `sonarr*` o `lidarr*` (p. ej. `radarr`, `radarr4k`, `radarr-anime`, `sonarr-es`, `lidarr`).

#### Ejemplo 3: Modo pasivo (*Zero-Config*)

```env
RSS_ENABLED=true
RSS_ARR_INSTANCES=
RSS_WATCHLIST_TTL_DAYS=30
```

> **Nota sobre URLs en `RSS_ARR_INSTANCES` y `<AllowedHosts>`:** si Radarr/Sonarr/Lidarr tienen configurado `<AllowedHosts>` en su `config.xml`, usar `host.docker.internal` puede devolver `HTTP 400`. Usa la IP LAN del servidor (p. ej. `http://192.168.1.10:7878`), la IP del puente Docker (`172.17.0.1`) o el nombre del contenedor si comparten red Docker.

---

### Paso 2. Activar RSS en Radarr, Sonarr y Lidarr

En cada aplicación (`Settings → Indexers → AirDC++ Bridge`):

1. Marca **Enable RSS** (*Activar RSS*).
2. Revisa las categorías configuradas:
   - **Radarr**: `2000` (y opcionalmente `2040` HD / `2045` UHD).
   - **Sonarr**: `5000` (y opcionalmente `5040` HD / `5045` UHD).
   - **Lidarr**: `3000`, `3010` (MP3), `3040` (Lossless) *(requiere `MUSIC_ENABLED=true`)*.
3. Pulsa **Test** y **Save**.

> **Nota sobre forks con `IsFallback`:** en Radarr/Sonarr el flag de indexador *fallback* solo aplica a búsquedas activas, no al RSS Sync. La variable `RSS_MIN_MISSING_AGE_HOURS` (12 h por defecto) cumple esa misma función en el RSS: deja margen para que tus indexadores principales capturen los estrenos primero y solo recurre a AirDC++ si siguen faltando pasadas esas horas.

---

## Referencia completa de variables

| Variable | Defecto | Rango válido | Descripción |
| --- | --- | --- | --- |
| `RSS_ENABLED` | `false` | `true` / `false` | Activa el worker de RSS Virtual y sirve los hallazgos acumulados en el feed Torznab. |
| `RSS_ARR_INSTANCES` | *(vacío)* | Lista `tipo\|url\|apikey` o JSON | Instancias Radarr/Sonarr/Lidarr cuyas listas *Wanted/Missing* se sincronizan. Si se deja vacío, usa modo pasivo (*Zero-Config*). |
| `RSS_SEARCH_INTERVAL` | `600` | `60` – `86400` s | Segundos base de espera entre búsquedas de fondo (se aplica jitter aleatorio `0.85x–1.25x`). |
| `RSS_MAX_SEARCHES_PER_HOUR` | `6` | `1` – `60` | Máximo de objetivos buscados en la última hora (persistido en SQLite). |
| `RSS_MAX_SEARCHES_PER_DAY` | `60` | `1` – `500` | Máximo de objetivos buscados en las últimas 24 horas (persistido en SQLite). |
| `RSS_MAX_VARIANTS` | `2` | `1` – `4` | Máximo de variantes de título probadas por objetivo en segundo plano (más bajo que `SEARCH_MAX_VARIANTS` para cuidar el hub). |
| `RSS_SEASON_INSPECT_MAX` | `3` | `0` – `20` | Máximo de carpetas padre ambiguas cuya lista parcial se abre por búsqueda de temporada en segundo plano (`0` desactiva inspección parcial en RSS). |
| `RSS_MIN_MISSING_AGE_HOURS` | `12.0` | `0.0` – `720.0` h | Horas de espera tras el estreno digital/emisión antes de la primera búsqueda RSS en AirDC++. Poner `0` para buscar sin espera. |
| `RSS_RETENTION_DAYS` | `14` | `1` – `90` días | Días que permanecen los hallazgos publicados en el feed RSS (`rss_items`) desde la última vez que se vieron. |
| `RSS_WATCHLIST_TTL_DAYS` | `30` | `1` – `180` días | Días que se mantiene un objetivo en **modo pasivo** antes de expirar (no aplica a objetivos sincronizados de `*arr`). |
| `RSS_SYNC_INTERVAL` | `1800` | `120` – `86400` s | Cada cuántos segundos se vuelve a consultar *Wanted/Missing* en las instancias `*arr` (30 min por defecto). |
| `RSS_INCLUDE_CUTOFF` | `false` | `true` / `false` | Si es `true`, añade también los títulos *Cutoff Unmet* (mejoras de calidad pendientes) de Radarr, Sonarr y Lidarr con prioridad más baja que los faltantes reales. |

---

## Endpoints de estado y control

| Endpoint | Autenticación | Uso |
| --- | --- | --- |
| `GET /health/rss` | Ninguna *(sin secretos ni URLs)* | Devuelve el estado en tiempo real: instancias conectadas, objetivos en watchlist, ítems publicados en el feed RSS, carpetas en caché y presupuesto consumido (`searches_last_hour` / `searches_last_day`). |
| `POST /rss/sync` | `?apikey=...` | Fuerza una sincronización inmediata de *Wanted/Missing* con las instancias `*arr`. |
| `POST /rss/check` | `?apikey=...` | Ejecuta 1 revisión controlada del siguiente objetivo vencido (o uno concreto pasando `?target_key=...`). Respeta el presupuesto horario/diario, el cooldown interactivo y la conexión del hub. |

### Ejemplo de respuesta de `GET /health/rss`

```json
{
  "enabled": true,
  "instances": [
    { "name": "radarr", "type": "radarr" },
    { "name": "sonarr", "type": "sonarr" }
  ],
  "watchlist": 42,
  "rss_items": 5,
  "folder_cache": 12,
  "searches_last_hour": 3,
  "searches_last_day": 18,
  "max_per_hour": 6,
  "max_per_day": 60
}
```

### Ejemplos con `curl`

```bash
# Ver estado del RSS Virtual
curl http://localhost:8001/health/rss

# Forzar sincronización con *arr ahora
curl -X POST "http://localhost:8001/rss/sync?apikey=TU_BRIDGE_API_KEY"

# Forzar 1 comprobación del siguiente objetivo vencido
curl -X POST "http://localhost:8001/rss/check?apikey=TU_BRIDGE_API_KEY"
```

---

## Qué verás en los logs

Con `LOG_LEVEL=INFO` los logs son concisos y muestran solo eventos relevantes (sin ruido de consultas RSS vacías):

- **Al arrancar**:
  ```text
  INFO  [rss] RSS Virtual activado | modo=arr(radarr,sonarr) intervalo=600s limite=6/h,60/dia espera_estreno=12.0h
  ```
- **Cuando cambia la watchlist al sincronizar `*arr`**:
  ```text
  INFO  [rss] RSS sync *arr | objetivos=42 (resueltos=1)
  ```
- **Cuando aparece un hallazgo nuevo para el feed**:
  ```text
  INFO  [rss] RSS hallazgo | Película 'Ejemplo' (2026) -> 2 nuevo(s) resultado(s) añadidos al feed (seleccionados=2/2)
  ```
- **Revisiones sin novedades o pausas por presupuesto**: solo aparecen con `LOG_LEVEL=DEBUG`.

---

## Preguntas frecuentes

- **¿Por qué al principio el feed RSS muestra un ítem «Resultado de validación (no descargar)»?**
  Mientras todavía no hay ningún hallazgo publicado en `rss_items` para una categoría (cine, series o música), el bridge devuelve ese elemento de validación con fecha fija (`2024-01-01`) para que el botón *Test* y los primeros *RSS Sync* de `*arr` pasen sin errores. En cuanto entra el primer hallazgo real de esa categoría, desaparece automáticamente.
- **¿`*arr` descargará el mismo archivo dos veces si el bridge vuelve a revisar el título?**
  No. Cada resultado conserva su `guid` y su `<pubDate>` original (`discovered_at`) inmutables, y copias idénticas de otros peers se deduplican antes de publicar. Además, si `*arr` ya tiene el archivo, lo tiene en cola o lo tiene en su *blocklist*, lo ignora automáticamente.
- **¿Es obligatorio tener `TMDB_API_KEY` para usar el RSS Virtual?**
  No es obligatorio (el bridge usa el título y año de `*arr` como respaldo si no hay clave TMDB), pero **es muy recomendable** porque permite buscar tanto por título localizado en español como por título original en inglés.
- **¿Cómo desactivo el RSS Virtual sin perder nada?**
  Cambia `RSS_ENABLED=false` en `.env`, ejecuta `docker compose up -d` y desmarca *Enable RSS* en el indexador `AirDC++ Bridge` de tus `*arr`.
