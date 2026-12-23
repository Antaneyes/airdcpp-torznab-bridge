# Investigación y afinado de búsquedas reales en AirDC++

> Fecha: 2026-12-23  
> Base analizada: `v2.1.0` (`706e13f`)  
> Entorno de prueba: AirDC++w `2.14.0` (API v1, feature level 10) conectado a un hub ADC real en español (~45 usuarios, ~4,1 PB compartidos totales, ~10,1 TiB compartidos propios, intervalo anti-flood de búsqueda ~15 s). Todas las pruebas se ejecutaron en modo solo lectura (sin iniciar descargas reales ni tocar la base de datos de producción).

## 1. Objetivo y metodología

Una vez desbloqueada la búsqueda real en el hub (al superar los 10 TB compartidos), se diseñó una batería creativa de **55 experimentos reales** sobre el hub + **21 pruebas de re-verificación end-to-end** tras aplicar las mejoras:

1. **Protocolo y comportamiento de AirDC++ / ADC (16 pruebas):** parámetros aceptados por `POST /api/v1/search/{id}/hub_search`, respuesta `queue_time`, `file_type` (`any` vs `video` vs `directory`), `min_size` vs `size_min`, sensibilidad a tildes y `ñ`, signos de puntuación (`-`, `/`, `·`), `excluded`, tiempos de llegada/estabilización y búsquedas consecutivas back-to-back.
2. **Películas / Radarr (16 casos + 3 nuevos de estrés):** títulos localizados frente a originales, sagas y numeración (`1`/`I`, `II`/`2`, `Parte dos`/`Parte 2`), títulos muy cortos (`It`), títulos que son o contienen años (`1917`, `Blade Runner 2049`, `2001: A Space Odyssey`), tildes/`ñ`, guiones y signos (`Spider-Man`, `Deadpool & Wolverine`, `WALL·E`, `Se7en`), búsquedas solo por `tmdbid` sin `q`, búsquedas sin `TMDB_API_KEY`, 4K/HDR/Remux e inferencia de idiomas.
3. **Series, temporadas completas y episodios sueltos / Sonarr (15 casos + 1 nuevo de estrés):** packs de temporada, carpetas multitemporada con inspección parcial de filelists, miniseries, anime, remakes con el mismo título (`Shōgun 1980` vs `2024`, `The Office UK` vs `US`), prefijos de spin-offs/documentales y episodios sueltos `S01E01`.
4. **Música / Lidarr (10 casos):** álbumes clásicos, álbumes homónimos (`Metallica / Metallica`), puntuación en artistas (`AC/DC`), artistas en español con tildes (`Rosalía`, `Extremoduro`), lanzamientos scene con guiones bajos y búsquedas libres (`q`).

En cada caso se contrastó la **respuesta cruda del hub** frente a lo aceptado/descartado por el bridge para detectar tanto **falsos positivos** (contenido erróneo colado) como **falsos negativos** (lanzamientos válidos perdidos).

---

## 2. Hallazgos clave en el protocolo AirDC++ / ADC

### 2.1. `queue_time` del hub mataba las búsquedas consecutivas y variantes 2+
Al enviar una segunda búsqueda antes de que pasen ~15 s desde la anterior, AirDC++ responde `200 OK` con:

```json
{
  "queue_time": 13477,
  "queued_count": 1,
  "search_id": "..."
}
```

El bridge ignoraba `queue_time` y empezaba el cronómetro de `search_timeout` (10 s por defecto) de inmediato: hacía polling durante 10 s mientras la búsqueda seguía en cola sin haberse enviado al hub, obtenía **0 resultados** y cerraba la instancia (`DELETE /api/v1/search/{id}`) antes de que llegara a ejecutarse.

**Prueba empírica back-to-back (3 búsquedas seguidas sin pausa):**

| Orden | Consulta | `queue_time` | Estrategia | Resultados crudos |
|---|---|---:|---|---:|
| 1ª | `Inception 2010` | `0 ms` | normal | **24** |
| 2ª | `Interstellar 2014` | `13 191 ms` | esperando `queue_time` | **32** |
| 3ª | `Gladiator 2000` | `13 477 ms` | comportamiento anterior (sin esperar) | **0** |

También se confirmó en vivo con `Shōgun` S01: la variante 1 (`Shōgun`) devolvió 5 resultados y pasó a la variante 2 (`Shogun`, 48 resultados reales) con `queue_time = 11 111 ms`, que antes moría siempre en timeout.

### 2.2. `size_min` era un typo ignorado y `min_size` + `file_type="video"` desbloquea resultados ocultos
- `app/services/airdcpp.py` enviaba `size_min=50*1024*1024`, que AirDC++ ignoraba silenciosamente (`"min_size": null` en la respuesta eco). El campo real de la API es `min_size`.
- En ADC, establecer `min_size` hace que los clientes remotos **no devuelvan directorios** (`Matrix 1999` con `any`: 83 archivos + 12 carpetas; con `any + min_size`: 40 archivos + 0 carpetas). Por tanto:
  - En **temporadas** (`season is not None`) **no** debe enviarse `min_size` (el typo había evitado romper el fallback por pura casualidad).
  - En **películas y episodios sueltos** (`season is None`), enviar `file_type="video"` + `min_size=50 MiB` elimina `.nfo`, `.jpg`, `.srt`, `.epub`, `.mp3` y `@eaDir` antes de que consuman el límite de resultados por usuario del protocolo ADC.

**Impacto medido en consultas ruidosas:**
- `Amélie` sin filtro de tipo devolvía **35 libros `.epub` de Amélie Nothomb** de 44 resultados totales.
- `It 2017` con `any` devolvía 369 elementos (solo 205 vídeos ≥ 50 MiB con TTH); con `file_type="video"` + `min_size=50 MiB` devolvió **347 vídeos con TTH (+144 lanzamientos de vídeo antes ocultos por el tope por usuario)**.

### 2.3. Diacríticos y signos de puntuación en el hub
Pruebas directas contra el hub:

| Consulta | Resultados crudos | Observación |
|---|---:|---|
| `El Señor de los Anillos 2001` | **68** | `ñ` es obligatoria; nadie comparte `Senor` |
| `El Senor de los Anillos 2001` | **0** | Confirma mantener la variante original primero |
| `Amélie` | **44** | 35 eran `.epub` |
| `Amelie` | **105** | Más del doble sin tilde aguda (`é` → `e`) |
| `Spider-Man 2018` | **43** | El guion literal restringe resultados |
| `Spider Man 2018` | **59** | **+37 %** resultados al separar con espacio |
| `AC/DC Back in Black` | **0** | `/` rompe ADC y quema `search_timeout` (10 s) + `queue_time` |
| `AC DC Back in Black` | **9** | Limpiando `/` a espacio |
| `ACDC Back in Black` | **14** | **+55 %** frente a `AC DC` |

### 2.4. `availability` (seeders/peers) siempre inflado a mínimo 2
AirDC++ devuelve `"users": {"count": 1, "user": {...}}`. El código hacía `len(users)` sobre un diccionario de 2 claves (`count` y `user`), por lo que cualquier resultado con 1 fuente reportaba `availability=2`.

### 2.5. Tiempos de llegada y estabilización
Con sondeos cada `0.5 s` se observó que varios resultados llegan entre `1.5 s` y `2.5 s` (en un caso pasó de 1 resultado en `1.51 s` a 38 en `2.01 s`). Los valores por defecto `search_poll_interval=1.0` y `search_stable_cycles=2` estabilizan con seguridad en 3–4 s sin cortes prematuros.

---

## 3. Problemas detectados en búsquedas reales (Películas, Series y Música)

| # | Área | Problema detectado con evidencia real | Causa raíz |
|---|---|---|---|
| 1 | Protocolo | Variantes 2+ y búsquedas consecutivas devolvían 0 resultados | `queue_time` de `hub_search` ignorado |
| 2 | Protocolo | Tope por usuario saturado por `.epub`/`.jpg`/`.srt`/`@eaDir` | Falta de `file_type="video"` + `min_size` en cine/episodios; typo `size_min` |
| 3 | Protocolo | `seeders`/`peers` nunca bajaba de 2 | `len(users)` sobre `dict` de 2 claves |
| 4 | Global | Nombres scene con `_` (`metallica-master_of_puppets-...`, `Matrix_1999`) no hacían match | `\w` en regex de Python incluye `_` (`[^\w]+` / `\w+`) |
| 5 | Películas | `1917` por `tmdbid` sin `q` devolvía **0 resultados**; búsquedas por ID no filtraban año | `MetadataClient` no extraía `release_date`/`first_air_date`; `_YEAR_TOKEN_RE.sub` y `title_roots` borraban títulos numéricos (`1917`, `Blade Runner 2049`) |
| 6 | Películas | Falsos positivos: `[WALL-E 2008.2] BURN-E (2008)` y `[Marvel Spider-Man 2018] Venom (2018)` aceptados; falsos negativos: `[Ciclo Keanu Reeves] - Matrix`, `[Ciclo Bruce Willis] - Jungla de cristal`, `[Ciclo Brad Pitt] - Seven`, `[Marvel X-Men 2024] Deadpool y Lobezno`, `[Matrix 1] Matrix` rechazados | No se retiraban prefijos `[Colección/Ciclo]` antes de medir posición ni se impedía hacer match dentro del prefijo |
| 7 | Películas | `Jungla de cristal 1 (1988)`, `El Señor de los Anillos 1 (2001)`, `Matrix I [1999]`, `Dune. Parte 2 (2024)` y `Version Extendida` sin paréntesis rechazados | `incompatible_number` bloqueaba el `1`/`I` inicial de saga; faltaban equivalentes `dos`/`two`/`ii` ↔ `2` y tokens de edición en `_TITLE_BOUNDARY_RE` |
| 8 | Películas | `[Atlantis 2001] Atlantis...mkv` no deduplicaba con su carpeta padre | Deduplicación no limpiaba prefijo `[...]` ni comparaba `(source_cid, carpeta_padre)` |
| 9 | Idiomas | `Seven (1995) [2160p AV1 EN ac3 5.0, EN ac3 2.0]` marcado como `Spanish`; perdidos `5.1Ingles`, `DTS(en-Us)`, `EN.DTS-HD.5.1`, `[1080p-es]` y `LAT-ING` | `_infer_languages` añadía `Spanish` incluso si ya había idioma explícito; `detect_languages` no contemplaba dígito pegado, locales `en-Us`, `en`/`es` técnicos fuera de corchetes ni resoluciones en `_TECH_BLOCK_RE` |
| 10 | Series | `"Ataque a los Titanes"` se buscaba como `"Ataque"` (137 carpetas ruido) | `title_roots` cortaba tras `"a"` (preposición española tratada como artículo inglés) y priorizaba raíces cortas sin año |
| 11 | Series | `Shogun (1980)` y `Shogun (1980) {tvdb-80284}` aceptados buscando `Shōgun (2024)` (`tvdb=392184`) | No se validaban etiquetas `{tmdb/tvdb/imdb-...}` ni año de estreno de la serie |
| 12 | Series | `Disney Gallery - Star Wars - The Mandalorian S01E01` y `Breaking Bad T1 - Extras` aceptados | `best_position <= 2` permitía palabras arbitrarias antes del título y no se descartaban `Extras` fuera de S00 |
| 13 | Series | La inspección de temporadas (`season_inspect_max=10`) gastaba cuota abriendo carpetas de otras temporadas (`S03`, `T4`), juegos de PC/VR, cómics, manga, audiolibros y spin-offs (`Relatos del 85`) | `_inspect_ambiguous_season_folders` no descartaba temporadas distintas, rutas no-TV ni títulos ajenos antes de abrir filelists |
| 14 | Series | Sufijos sintéticos salían como `WEB DL`, `H 264`, `EAC3 5 1` o vacíos si un episodio variaba o si la calidad estaba en la carpeta raíz | `_SEP_RE` convertía `.` y `-` en espacios; unanimidad estricta al 100 % y falta de fallback al nombre de la carpeta padre |
| 15 | Música | `AC/DC Back in Black` devolvía 0 (20 s totales); álbum homónimo `Metallica / Metallica` aceptaba 22 falsos positivos (carpetas raíz de discografía de 11 GB, `1984 Metallica - Ride The Lightning`, `metallica-2009-05-04_stockholm_swe`, `Tribute`); `[Covers]` de 193 MB aceptados; scene FLACs rechazados; formatos `2008-Título`, `1991. Título`, `04 -Título` mal formateados | `/` sin limpiar en variantes; `split_artist_prefix` incompleto; carpetas raíz sin distinguir de álbum homónimo; falta de filtro de rutas de carátulas; `_REST_YEAR_RE` y `_LEADING_INDEX_RE` limitados |

---

## 4. Mejoras implementadas

- **[app/services/airdcpp.py](file:///home/josh/Proyectos/airdcpp-torznab-bridge/app/services/airdcpp.py)**
  - Espera automática de `queue_time` devuelto por `hub_search` (tanto en búsquedas normales como en `_search_and_download`, con tope seguro).
  - Uso de `file_type="video"` + `min_size=50 MiB` en búsquedas no-temporada con extensiones de vídeo; eliminación del typo `size_min`.
  - Corrección del cálculo de `availability` leyendo `users["count"]`.
  - Pre-filtrado inteligente en `_inspect_ambiguous_season_folders`: descarta carpetas con otro número de temporada (`SEASON_RE`), rutas no-TV (`/Juegos PC/`, `/Comics/`, `/Manga/`, `/Meta Quest/`, `/Musica/`, etc.), `Extras`, y aplica `folder_filter` por título/ID/año antes de abrir listas parciales, priorizando carpetas multitemporada y de mayor tamaño.
  - Reescritura de `_common_technical_suffix` con tokens canónicos compatibles con Sonarr (`WEB-DL`, `H.264`, `H.265`, `DDP 5.1`, `EAC3 5.1`, `BDRemux`, `AV1`), consenso por mayoría (≥ 80 %) con equivalencias (`x265`/`H.265`/`HEVC`, `x264`/`H.264`/`AVC`) y fallback tanto a la subcarpeta de temporada como a la carpeta raíz.

- **[app/services/metadata.py](file:///home/josh/Proyectos/airdcpp-torznab-bridge/app/services/metadata.py)**
  - Extracción de `year` (`release_date` / `first_air_date` en TMDB y `premiered` en TVMaze) y `tmdb_id` resuelto en `MediaMetadata`.

- **[app/utils/text.py](file:///home/josh/Proyectos/airdcpp-torznab-bridge/app/utils/text.py)**
  - `_NON_WORD_RE = re.compile(r"[\W_]+")` para separar correctamente nombres con `_`.
  - `title_roots` seguro ante títulos numéricos (`1917`, `Blade Runner 2049`) y preposiciones españolas (`Ataque a los Titanes`, `Bajo la misma estrella`).
  - `search_variants` sin año (series) prioriza títulos completos frente a raíces de una palabra.
  - `detect_languages` ampliado para `5.1Ingles`, locales `es-ES`/`en-US`, abreviaturas técnicas `es`/`en`/`lat` y resoluciones/códecs en bloques entre corchetes (`[1080p-es]`).

- **[app/services/search.py](file:///home/josh/Proyectos/airdcpp-torznab-bridge/app/services/search.py)**
  - Año automático desde TMDB en búsquedas de películas por ID sin `q`.
  - Retirada limpia de prefijos `[Ciclo ...]` / `[Grupo]` antes de validar inicio de título; solo se tolera 1 token previo si es año o índice numérico.
  - Preservación de títulos numéricos (`1917`), tolerancia a primera entrega de saga (`1`/`I` con año coincidente), equivalentes numerales (`dos`/`two`/`ii` ↔ `2`, etc.), ampliación de `_TITLE_BOUNDARY_RE` y rechazo de `Extras`/`Bonus`/`Featurettes` fuera de temporada 0.
  - Validación de `{tmdb/tvdb/imdb-...}` (rechazo ante conflicto, +15 puntos si coincide) y rechazo de series con año de estreno muy anterior al oficial (`Shogun 1980` vs `2024`).
  - Deduplicación archivo/carpeta considerando prefijos `[...]` y coincidencia directa de `(source_cid, carpeta_padre)`.
  - `_infer_languages` ya no añade `Spanish` sobre un lanzamiento que declara explícitamente solo otro idioma.

- **[app/utils/music.py](file:///home/josh/Proyectos/airdcpp-torznab-bridge/app/utils/music.py) y [app/services/music.py](file:///home/josh/Proyectos/airdcpp-torznab-bridge/app/services/music.py)**
  - Separación de `_`, soporte de nombres scene (`artist-album-...`) y prefijos `CD`/`LP`/`Disc`.
  - Limpieza de `/` en variantes (`AC/DC` → `ACDC`, `AC DC`).
  - Protección completa de álbumes homónimos (carpetas raíz de discografía, `Artista (Año) - Otro Álbum`, `Año Artista - Otro Álbum`, bootlegs scene y `Tribute`).
  - Exclusión de rutas `[Covers]`/`Artwork`/`Scans`/`@eaDir`/cómics/conciertos y mejora de `display_name` (`YYYY-Título`, `YYYY. Título`, `YYYY Título`, `04 -Título`, `08 Título`, retirada de prefijo scene redundante y ampliación de carpetas genéricas).

---

## 5. Verificación real antes vs. después (hub en vivo)

Todas las pruebas de verificación se ejecutaron contra el hub real con el código definitivo sin atajos (validando también el XML Torznab generado):

| Caso de prueba real | Antes (`v2.1.0`) | Después | Mejora comprobada |
|---|---|---|---|
| `1917` solo `tmdbid=530915` (`q=None`) | **0 resultados** | **29 resultados** (4,14 s) | Año TMDB + preservación de título numérico |
| `The Matrix` solo `tmdbid=603` (back-to-back sin pausa) | 0 en back-to-back; perdía `[Ciclo Keanu]`, `[Matrix 1]`, `Matrix I` | **35 resultados** (14,75 s); recupera los 3, `#1` con `{tmdb-603}` | `queue_time` + prefijos `[...]` + saga `1`/`I` + boost ID |
| `WALL·E (2008)` | Colaba `[WALL-E 2008.2] BURN-E` | **23 resultados**, `BURN-E` eliminado | Prefijo `[...]` no cuenta como título |
| `Spider-Man (2018)` | Colaba `[Marvel Spider-Man 2018] Venom` | **18 resultados**, `Venom` eliminado | Falso positivo crítico eliminado |
| `Dune: Part Two (2024)` | Descartaba `Dune. Parte 2 (2024).mkv` | **30 resultados**, `Parte 2` recuperado | Equivalencia `dos`/`two` ↔ `2` |
| `Seven (1995)` | Descartaba `[Ciclo Brad Pitt]`; marcaba `EN ac3` como `Spanish` | **17 resultados**, `[Ciclo]` `#1` y `EN ac3` solo `['English']` | Idioma exacto + prefijo `[Ciclo]` |
| `Oppenheimer (2023)` | Perdía `English` en `5.1Ingles` y `EN.DTS-HD` | Ambos detectan `['Spanish', 'English']` | `detect_languages` afinado |
| `2001: A Space Odyssey` solo `tmdbid=62` | Sin año en búsqueda | **20 resultados** limpios (4,20 s) | Caso estrés nuevo |
| `El viaje de Chihiro` (`Spirited Away 2001`) | — | **13 resultados** limpios (4,39 s) | Caso estrés anime/japonés |
| `Bajo la misma estrella (2014)` | `title_roots` la cortaría a `"Bajo"` | **8 resultados** limpios (4,36 s) | Protección de preposiciones |
| `Shōgun (2024)` S01 (`tvdb=392184`) | Variante 2 moría por `queue_time`; colaba `Shogun (1980)` y `{tvdb-80284}` | **10 resultados** 2024 puros, `1980` y `{tvdb-80284}` eliminados | `queue_time` + ID externo + año estreno |
| `Breaking Bad` S01 | Colaba `T1 - Extras`; etiquetas `WEB DL` / `5 1` | **12 resultados**, `Extras` eliminado, `WEB-DL`/`BDRemux`/`5.1` limpios | Filtro extras + sufijos Sonarr |
| `Ataque a los Titanes` S01 | Buscaba `"Ataque"` (6 aceptados) | **10 resultados** buscando título completo | `title_roots` + pre-filtrado de carpetas |
| `The Mandalorian` S01E01 | Colaba `Disney Gallery - Star Wars - The Mandalorian` | **9 resultados**, `Disney Gallery` eliminado | Inicio estricto de título |
| `The Office` (US) S02 (`tvdb=73244`) | — | **11 resultados** US (2005) sin mezcla con UK (2001) | Caso estrés remake |
| Música: `Metallica / Master of Puppets` | 8 resultados (3 scene FLAC rechazados) | **11 resultados** (3 scene FLAC recuperados, título limpio) | Tokenización `_` + prefijo scene |
| Música: `Metallica / Metallica` | **28 resultados (22 falsos positivos)** | **6 resultados (6/6 Black Album 1991, 100 % precisión)** | Homónimos + `Año Artista -` + `Tribute` |
| Música: `AC/DC / Back in Black` | 20,03 s (variante 1 = 0, timeout + `queue_time`) | **12 resultados en 3,84 s** (**5,2× más rápido**) | Limpieza de `/` en variantes |
| Música: `Pink Floyd / Dark Side of the Moon` | 21 resultados (colaba 2 `[Covers]`, perdía `LP 09`/`CD3`/`5.1`) | **23 resultados**, `[Covers]` eliminados y `LP 09`/`CD3`/`5.1` recuperados | Filtro rutas + prefijos disco |
| `availability` (todos los casos) | Siempre `≥ 2` | Exacto (`1..5`) | Lectura de `users["count"]` |

---

## 6. Validación técnica y posibles líneas futuras

- **Tests unitarios:** `74 passed` (se añadieron pruebas de regresión para todos los casos descubiertos en vivo).
- **Calidad estática:** `ruff check app tests` limpio y `pyright` con `0 errors, 0 warnings`.
- **Ideas futuras detectadas durante la investigación:**
  - Inspección opcional de subcarpetas `CD1`/`CD2` en `MusicSearchService` cuando un álbum multidisco no tiene archivos de audio en su raíz.
  - Opcionalmente detectar idiomas adicionales (`French`, `Japanese`, `German`, `Italian`, `Korean`) en `detect_languages` cuando aparezcan explícitos en etiquetas tipo `(es,fr)` o `(es,jp)` para usuarios con perfiles de idioma original en Radarr/Sonarr.
  - Exponer `MAX_QUEUE_WAIT` como variable de entorno configurable por si un hub usa intervalos anti-flood superiores a 30 s.
