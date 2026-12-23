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

## 6. Ronda 2: consultas reales de *arr y taxonomía de carpetas desordenadas en series

En una segunda fase se analizaron los logs reales de Sonarr y Radarr (para ver las URLs exactas que envían al bridge), se abrió y recorrió el árbol real (hasta 2 niveles de profundidad, cerrando cada lista al terminar) de **12 series reales** con organización caótica en el hub (`La que se avecina`, `Aquí no hay quien viva`, `Breaking Bad`, `Stranger Things`, `Friends`, `Los Simpson`, `Perdidos`, `Dragon Ball Z`, `South Park`, `Prison Break`, `Dexter`, `The Walking Dead`) y se contrastaron **11 consultas exactas tipo Sonarr/Radarr** frente al contenido real del hub.

### 6.1. Diferencias detectadas en cómo consulta *arr vs. qué hace el bridge

1. **Sonarr v4 soporta `tmdbid` en `tv-search`**, pero `caps_xml()` solo anunciaba `q,season,ep,imdbid,tvdbid`.
2. **Búsquedas solo por `tvdbid` o con `imdbid` sin enlace en TMDB/TVMaze:**
   - `MetadataClient._tmdb_details` no consultaba TMDB `/3/find/{tvdb_id}?external_source=tvdb_id`: buscar `Game of Thrones` solo por `tvdbid=121361` no resolvía *"Juego de tronos"* y devolvía 3 bandas sonoras (`OST` / `[FLAC]`) de 5 resultados.
   - `MetadataClient._tvmaze_titles` solo probaba `imdb` si llegaban `imdbid` + `tvdbid`, sin fallback a `thetvdb` ante `404`: en anime como `Dragon Ball Z` (`imdbid=tt0214341&tvdbid=81472`) tanto TMDB como TVMaze devolvían vacío → **0 resultados en 0,28 s**.
3. **Sonarr envía años en `q` para series (`q=Shogun 2024`, `q=Infamy 2026`):**
   - El bridge tomaba `query_year` como `year` obligatorio también en TV, descartando cualquier temporada/episodio cuyo nombre no repitiera el año (`Shogun.S01.2160p.WEB-DL`). En series ese año debe usarse solo como `tv_first_air_year` para descartar remakes anteriores (`Shogun 1980`) y retirarse de la primera variante enviada al hub.
4. **Radarr en fallback `t=search` envía `q` sin tildes ni `ñ` ni dos puntos** (`El senor de los anillos La comunidad del anillo 2001`): verificado en vivo que TMDB `/3/search/movie` lo resuelve bien a `tmdb-120` y recupera 30 resultados limpios.

### 6.2. Taxonomía real de carpetas desordenadas en el hub DC++

| Patrón real encontrado en el hub | Ejemplos reales observados | Qué pasaba antes | Solución aplicada |
|---|---|---|---|
| **Carpeta de temporada única que miente (varias temporadas planas)** | `The walking dead (2010) T6 [Bdrip 1080p]` (211,07 GB, contiene **T6 y T7 mezcladas**) | Aceptada a ciegas por `T6` (descargaba 211 GB con T7 dentro) | Carpetas explícitas sospechosas (`dirs ≥ 1`, `files ≥ 25` o `size ≥ 80 GiB`) se inspeccionan y se reemplazan por bundle selectivo (`selected_files`) con **solo T6** (134,09 GB, 16 eps) |
| **Carpeta de temporada única con otra temporada en subcarpeta** | `La que se avecina T11 [HDTV 1080i]` (151,95 GB, archivos `.ts` de T11 + subcarpeta `Temporada 12` de 98,59 GB) | Aceptada a ciegas descargando T11+T12 (y `.ts` ni siquiera estaba en `VIDEO_EXTENSIONS`) | Añadido `.ts`/`.webm`; al detectar subcarpetas en raíz explícita, crea bundle selectivo solo con los 13 `.ts` de T11 (**53,37 GB**, sin `Temporada 12`) |
| **Carpeta de temporada única mentirosa con toda la serie sin numerar por temporada** | `Season 2 - Dragon Ball Z` (69,18 GB, **291 archivos** `Dragon Ball Z 001..291.mkv`) | Aceptada a ciegas como Temporada 2 | Inspección distingue `invalid` (lista leída y contenido no válido) frente a `unavailable` (usuario offline) y suprime la carpeta mentirosa |
| **Packs multitemporada que engañan al regex de temporada única** | `Breaking Bad [Las 5 Temp.]`, `Dexter [Las 8 Temp.]`, `Lost [Las 6 Temp.]`, `Stranger Things [Temp. 1 a 3]` (lleva T1–T5), `Los.Simpson.S09-12`, `Dragon Ball Z S01-S09` (398 GB) | Aceptados a ciegas al buscar S05/S08/S06/S01/S09 y saltados al buscar el resto de temporadas | Nuevo `MULTI_SEASON_RE` / `is_multi_season_name`: nunca se aceptan a ciegas; siempre pasan a inspección para extraer la subcarpeta o los archivos de la temporada exacta y limpian el rango del título sintético |
| **Carpeta de temporada anidada a 2 niveles por calidad** | `La que se avecina [tvdb=82753]/Temporada 11/1080p/`, `The Walking Dead [tvdb=153021]/Temporada 6/1080p/`, `Los Simpson [tvdb=71663]/Temporada 10/1080p/`, `Aquí no hay quien viva [tvdb=80103]/Temporada 1/360p/` | `_inspect_partial_filelist` veía 0 vídeos en `Temporada X/` y devolvía `None` | Descenso automático de 1 nivel extra si la subcarpeta de temporada tiene 0 vídeos y 1 sola subcarpeta no-Extras/`@eaDir`, heredando su nombre (`1080p`) en el sufijo técnico |
| **Temporada con subcarpeta `Extras` o `@eaDir`** | `Breaking Bad T3` (subcarpetas `Extras` 5,1 GB + `@eaDir`), `Perdidos T4` (`Extras` 8,58 GB), `Los Simpson - Temporada 11/Temporada 11 - Extras` | Descargaba GB de extras/`@eaDir`, o podía elegir `Temporada 11 - Extras` como `target` | Ignora `Extras`/`@eaDir` al elegir `target` y genera bundle selectivo solo con episodios cuando hay subcarpetas en raíz |
| **Episodios combinados (dobles/triples) y `S00EP01`** | `Friends 10X17x18 El Último.mkv`, `Friends 9X23x24.mkv`, `Breaking Bad S00EP01.mp4` | `10X17x18` no casaba `episode_marker` y dejaba hueco en `1..18`, descartando toda la temporada | Nuevo `episode_markers()` que extrae todos los episodios cubiertos (`10x17x18` → `[(10,17),(10,18)]`, `S01E01E02`, `S01E01-E02`, `1x01-02`, `S00EP01`) |
| **Un vídeo extra o especiales `S00` dentro de una subcarpeta de temporada** | `Prison Break/Temporada 4/` (22 eps + `Evasion Final.mkv`), `Aquí no hay quien viva/T03/` (`seasons=[0, 3]`) | Un solo vídeo extra o especial `0x` invalidaba toda la temporada | En subcarpeta `target` explícita se toleran especiales `S00` y hasta 1–2 extras sin numerar (≤ 20 % del total) |
| **Subcarpeta explícita con archivos solo numerados** | `Aquí no hay quien viva/Temporada 1/` (`01 - Érase una mudanza.mkv`..`17`), `Temporada 2/` (`18 - ...`..`31`) | Sin `1x`/`S01` en el archivo se descartaban las 5 temporadas | Dentro de una subcarpeta `target` explícita sin otras temporadas, se acepta secuencia contigua limpia `^\d{1,3}[-._ )]` (`1..N` o absoluta `K..K+N-1`) |
| **Bandas sonoras colándose en TV** | `Game of Thrones Season 1 (2011) OST` (80 MB), `Game of Thrones - Season 1 soundtrack [FLAC]` (310 MB), `VA - Dexter Season 5 [FLAC]` (370 MB) | Aceptadas como packs de temporada | Rechazo de carpetas con marcadores de audio (`OST`/`BSO`/`Soundtrack`/`FLAC`/`MP3`) y mínimo de 200 MiB para carpetas de temporada |

### 6.3. Verificación en vivo antes vs. después (Ronda 2 — 11 casos *arr)

| Consulta tipo *arr | Antes de Ronda 2 | Después de Ronda 2 |
|---|---|---|
| Sonarr `La que se avecina` S11 (`tvdb+imdb+tmdb`) | 9 resultados (incluía `T11` de **151,95 GB** con `Temporada 12` dentro; perdía `Temporada 11/1080p/`) | **10 resultados**: `T11` saneado a **53,37 GB (`sel=13` `.ts`)** sin T12 + recuperado `Temporada 11/1080p/` (83,45 GB) |
| Sonarr `Game of Thrones` S01 (solo `tvdbid=121361`) | 5 resultados (**3 eran OST/FLAC**, sin *"Juego de tronos"*) | **12 packs limpios** de *"Juego de tronos"* (incl. 4K Remux 251,8 GB), **0 bandas sonoras** |
| Sonarr `Dragon Ball Z` S01 (`imdbid+tvdbid`) | **0 resultados** (`titles=[]`) | **7 packs S01 limpios** (incl. 4K UHDRemux y `sel=39`), **0 fugas de `S01-S09` (398 GB)** |
| Sonarr `Breaking Bad` S05 | Colaba `[Las 5 Temp.] [Serie Completa]` (45,25 GB) | **11 packs S05 puros**, `T5` saneado (`sel=8` sin `Extras`/`@eaDir`), **0 fugas de serie completa** |
| Sonarr `The Walking Dead` S06 | Colaba `T6` de **211,07 GB** (T6+T7 mezcladas) | **9 packs S06 puros**: `T6` saneado a **134,09 GB (`sel=16`)** + recuperado `Temporada 6/1080p/` (76,80 GB) |
| Sonarr `Shogun 2024` S01 (`q` con año) | 7 resultados (perdía lanzamientos sin `2024`) | **10 resultados 2024 puros** (recupera `Shogun S01` sin año, sigue descartando 1980) |
| Sonarr `Aquí no hay quien viva` S01 | 9 resultados (perdía `01 - Érase...` y `Temporada 1/360p/`) | **11 packs S01**: recupera ambos (`9,13 GB` solo numerados + `9,30 GB` anidado `360p/`) |
| Sonarr `Friends` S10 | — | **8 packs S10 limpios** (incl. `sel=17` con episodio combinado) |
| Sonarr `Prison Break` S04 | — | **7 packs S04 limpios** |
| Sonarr `Los Simpson` S10 | — | **11 packs S10 limpios** (incl. anidado `1080p/` y `sel=23`) |
| Radarr `t=search` sin tildes (`El senor de los anillos... 2001`) | 30 resultados | **30 resultados limpios** |

---

## 7. Ronda 3: Auditoría a 3 bandas (`DC crudo → Bridge vivo → Parser real de Radarr/Sonarr`)

Tras desplegar la Ronda 2 en Docker, lanzamos dos nuevas baterías sobre el hub real:
1. **20 casos de estrés** (apóstrofos, siglas con puntos, retitulados, números romanos, títulos de 2 letras/numéricos, episodios dobles, `S00` especiales, colisiones anime vs. live-action).
2. **Auditoría a 3 bandas con 12 títulos reales sacados de las bibliotecas locales de `radarr`, `radarr-4k`, `sonarr` y `sonarr-4k`**: comparando **resultados crudos en AirDC++** → **XML Torznab real del bridge (`:8000`)** → **parseo real mediante `/api/v3/parse`** en las 4 instancias `*arr` (comprobando emparejamiento de película/serie, temporada completa, calidad —incluidas las calidades `-mHD` de los forks—, idioma y disparo de Custom Formats como `Idioma - Español`, `HDO HDC`, `HDS` y `noremux`).

### 7.1. Hallazgos críticos descubiertos con el parser real de Radarr y Sonarr

1. **Radarr y Sonarr ignoran `<torznab:attr name="language">` y solo detectan el idioma desde `<title>`:**
   - Aunque el bridge detectaba `Spanish` en >95 % de los lanzamientos españoles (`[spa, eng]`, `[ESP-ENG]`, `[Dual]`, `AC3(es,en)`, `DTS ES`), Radarr devolvía `langs=['Unknown']` o solo `['English']`: en 5 películas reales solo **9 de 111 lanzamientos (8 %)** disparaban el Custom Format `Idioma - Español`.
   - Añadiendo `SPANISH` al título Torznab cuando el bridge confirma español (y no está ya explícito como `Spanish`/`Castellano`/`Español`, sin tocar nunca lanzamientos declarados solo en inglés), el CF `Idioma - Español` pasa a dispararse de forma consistente.
2. **100 % de las carpetas españolas con `T1`/`T6`/`Temporada 3` fallaban por completo en Sonarr (`parsedEpisodeInfo = None`):**
   - Sonarr no reconoce `T1`, `T6`, `Temporada 3`, `6ª Temporada` ni `[MEGAPACK]` al principio. Normalizar a `S01`/`S06`/`S03` y retirar prefijos de grupo/colección (`[MEGAPACK]`, `[.HDG]`, `[Ciclo ...] - `, índices `01. `/`11. `) eleva el parseo a 100 %.
3. **Etiquetas `{tmdb-...}` / `{tvdb-...}` y `(YYYY)` en alias españoles rompían el emparejamiento de Sonarr:**
   - `Cómo conocí a vuestra madre (2005) {tmdb-1100} S01` → **0/6** emparejamientos en Sonarr; `Aquí no hay quien viva (2003) {tmdb-2282} S03` → solo **3/12**; `ONE PIECE (2023) {tvdb-392276} S01` → `series=None`.
   - Sonarr quita `(YYYY)` en títulos primarios en inglés, pero falla al buscar alias españoles con año y siempre falla si `{tmdb/tvdb}` queda delante de `Sxx` (los IDs ya viajan en `<torznab:attr>`).
4. **Etiquetas de calidad españolas degradadas a `WEBDL-720p`, `SDTV`, `WEBDL-480p` o `Unknown` (18 fallos en 12 títulos reales):**
   - `BR1080`/`BR1080p` → `WEBDL-720p` (normalizado a `BluRay 1080p` → `Bluray-1080p`).
   - `BRM1080` → `WEBDL-720p` (normalizado a `BluRay mHD 1080p` → `Bluray-1080p-mHD`).
   - `BDrip1080p` → `SDTV` (normalizado a `BDRip 1080p` → `Bluray-1080p`).
   - `m1080p` / `m2160p` / `WEB DL m1080p` → `SDTV` / `WEBDL-720p` / `WEBDL-480p` / `Bluray-480p` (normalizado a `mHD 1080p` / `mHD 2160p` / `WEB-DL` → `WEBDL-1080p-mHD`, `WEBDL-2160p-mHD`, `Bluray-1080p-mHD`).
   - `BDremux` / `UHDRemux` sin resolución (`p`) o `UHDRemux 2160` → `WEBDL-720p` (normalizado a `BDRemux 1080p` / `UHDRemux 2160p` → `Remux-1080p` / `Remux-2160p`).
   - `[4KHDR]` / `[1080]` delante de `Sxx` → `Unknown` (normalizado y movido detrás de `Sxx` → `2160p HDR` / `1080p`).
   - Todas las etiquetas de grupos/CF (`[HDO]`, `[HDC]`, `[HDCity]`, `[GrupoHDS]`, `[HDSpain]`, `Remux`, `VOSE`, `LAT`) y `result.source_name` (identidad real para AirDC++) se conservan intactas.
5. **Bugs adicionales cazados y corregidos en la batería de 20 casos:**
   - **Resolución `Master 4K` sobre `1080p`**: `Dark (2017) T1 [Master 4K-WEBRip 1080p]` se marcaba como **`2160p`**; ahora cualquier resolución explícita (`1080p`/`720p`) prevalece siempre sobre `4K`/`UHD`.
   - **Títulos no latinos de TVMaze**: `Breaking Bad` recibía el AKA en **hebreo** (`שובר שורות`) porque TVMaze devolvía `country=None`, desperdiciando ~35 s en dos búsquedas vacías (`64,1 s → 14,3 s`). Ahora solo se aceptan AKAs `ES` y `search_variants` omite scripts no latinos si existen títulos latinos.
   - **Especiales (`season=0`)**: `season_pattern(0)` ahora reconoce `Specials`/`Especiales` y `_validate_season_videos` permite episodios no contiguos en `S00`.
   - **Colisión de años en series homónimas**: `One Piece` anime (`1999`) aceptaba `One Piece (2023) S01` live-action porque solo se comprobaba límite inferior de año; ahora se rechazan años de estreno `> first_year + 2` antes del marcador de temporada o en `S01`.
   - **Apóstrofos, siglas, retitulados y `La saga ...`**: colapso de apóstrofos (`Ocean's` ↔ `Oceans`), siglas con puntos (`E.T.` ↔ `ET`, `A.I.` ↔ `AI`), prefijo `La saga ` (`Crepúsculo`), tolerancia por unión de alias + bypass cuando coincide `{tmdb/tvdb/imdb}` con título presente (recupera los 10 lanzamientos perdidos de `La guerra de las galaxias Episodio IV (1977)` sin colar subcarpetas genéricas `Season 1`).
   - **Episodios combinados en búsqueda de episodio suelto**: `_filter_and_score` usa `episode_markers()` (soporta `10X17x18`, `S01E01-E02`, `S01EP01`) y `_TITLE_BOUNDARY_RE` acepta `10x17x18`.

### 7.2. Verificación en vivo antes vs. después (Ronda 3 — Bridge Docker + parsers reales de `*arr`)

| Caso real (`*arr` destino) | Antes (Ronda 2) | Después (Ronda 3 en vivo) |
|---|---|---|
| `How I Met Your Mother` S01 (`sonarr`) | match **0/6**, fail=1, q_bad=1, es=4/6 | match **6/6** *(tras blindar `Season 1`)*, fail=0, **q_bad=0**, **es=6/6** |
| `Aquí no hay quien viva` S03 (`sonarr-4k`) | match **3/12**, fail=1, q_bad=1, es=4/12 | match **12/12 (100 %)**, fail=0, **q_bad=0**, **es=12/12** |
| `Better Call Saul` S06 (`sonarr`) | match **8/9**, fail=1, q_bad=1 | match **9/9 (100 %)**, fail=0, **q_bad=0** |
| `Fallout (2024)` S01 (`sonarr-4k`) | match 12/12, q_bad=1 (`[4KHDR]`), es=7/12 | match **12/12**, **q_bad=0**, **es=8/12** (`[HDO]` gana `Idioma - Español`) |
| `One Piece` anime S01 (`sonarr`) | 11 resultados (**3 eran live-action 2023**) | **8/8 anime puro** (**0 fugas de 2023**), **es=8/8**, **q_bad=0** |
| `Dark` S01 (`sonarr`) | `[Master 4K-WEBRip 1080p]` salía como **2160p** | **11/11** (`1080p`/`720p` reales, **0 falsos 2160p**), **q_bad=0** |
| `Breaking Bad` S00 (`sonarr`) | **64,13 s** (buscando hebreo `שובר שורות`) | **14,30 s** (4,5× más rápido, sin variantes no latinas) |
| `La guerra de las galaxias` (1977) (`radarr`) | 9 resultados (11 `Episodio IV` rechazados) | **19/19 (100 %)**, **es=19/19**, **q_bad=0** (`WEBDL-1080p-mHD` correcto) |
| `Gladiator` (2000) (`radarr`) | match 22/28, **es=1/28**, q_bad=1 | match **26/27 (96 %)**, **es=17/27**, **q_bad=0** |
| `The Batman` (2022) (`radarr`) | match 22/24, **es=1/24**, q_bad=3 | match **23/23 (100 %)**, **es=10/23**, **q_bad=0** |
| `Dune: Parte dos` (2024) (`radarr-4k`) | match 28/30, **es=4/30**, **q_bad=6** | match **27/29**, **es=26/29 (90 %)**, **q_bad=0** |
| `Amanecer - Parte 1` (2011) (`radarr`) | match 9/9, **es=1/9** | match **9/9 (100 %)**, **es=9/9 (100 %)**, **q_bad=0** |
| `Good Time` (2017, pendiente en `radarr-4k`) | 6 falsos positivos en DC crudo → **0** en bridge | Confirmado: la película no está en el hub, **0 falsos positivos** |

**Resumen global en vivo:** de **18** calidades mal clasificadas y **5** fallos totales de parseo en `*arr` a **0** calidades mal clasificadas y **0** fallos de parseo; detección real de `Idioma - Español` en películas multiplicada por **>10×** (del ~8 % al ~85 % de las películas con señal en español).

### 7.3. Integración y verificación en vivo de la Issue #18 y la PR #17

Se revisaron los casos reales reportados en la **Issue #18** y las aportaciones de la **PR #17**, integrando lo que faltaba sin regresiones:

1. **Issue #18 (`title_roots` y `_TITLE_BOUNDARY_RE`):**
   - `title_roots()` ya no trunca títulos de ≥3 palabras a raíces cortas (<4 letras como `"Si"`) ni a conectores/adverbios/verbos comunes en español e inglés (`si`, `como`, `cuando`, `donde`, `solo`, `when`, `how`, etc.), manteniendo intactos casos tipo `Atlantis The Lost Empire 2001` → `Atlantis`.
   - Se eliminaron de `_TITLE_BOUNDARY_RE` palabras sueltas de 2 letras que chocan con español/inglés (`es`, `en`, `de`, `it`, `us`, `v`), eliminando falsos positivos como *«Si es martes, es asesinato»* o *«Perdidos en el espacio»*.
2. **PR #17 (SkyHook canónico + filtro por `air_dates` en homónimas sin año):**
   - `MetadataClient._sonarr_details` consulta SkyHook (`skyhook.sonarr.tv/v1/tvdb/shows/en/{tvdb_id}`) en paralelo con TMDB/TVMaze (~25–90 ms) para obtener `canonical_title`, `year` y `air_dates`, **sin volcar `alternativeTitles` ruidosos** y manteniendo el título en español de TMDB primero al buscar en el hub.
   - En series homónimas (`shares_title`, p. ej. `ONE PIECE (2023)`, `Ghosts (US)`), las carpetas sin año cuya fecha real de compartición (`published_at > 0`) es >30 días anterior a la emisión se descartan automáticamente (sin falsos descartes cuando `time == 0`, y tomando la fecha real de la subcarpeta/vídeos inspeccionados).
   - El título publicado para Sonarr se renombra al título canónico de SkyHook tras inferir idiomas (`_infer_languages`), conservando `source_name`, calidades normalizadas, tags de Custom Formats (`[HDO]`, `[GrupoHDS]`, etc.) y `SPANISH`, eliminando `importBlocked` tanto en Sonarr oficial como en forks.

| Caso real (Issue #18 / PR #17) | Resultado en vivo (Bridge Docker → `*arr`) |
|---|---|
| Issue #18: `Si la vida te da mandarinas` S01E01 (`tvdb=428338`) | **4/4** `When Life Gives You Tangerines (2025) S01E01`, **0** *Si es martes*, **q_bad=0** |
| Issue #18: `Si la vida te da mandarinas` S01 (`tvdb=428338`) | **4/4** packs S01 (17–26 GB), sin búsquedas en coreano ni `"Si"`, **q_bad=0** |
| Issue #18: `Puñales por la espalda` 2019 (`tmdb=546554`) | **17/17** 2019 puros (**0** secuelas 2025), **17/17 `Idioma - Español`**, **q_bad=0** |
| PR #17: `Complete Unknown` 2016 (`imdb=tt4230700`) | **0/0** (**0** falsos *A Complete Unknown 2024*) |
| PR #17: `ONE PIECE (2023)` S01 (`sonarr-4k`) | **10/10 (100 %)** *(antes 4/11)*, carpetas anime antiguas filtradas por `air_dates`, **q_bad=0** |
| PR #17: `Ghosts (US)` S01 (`sonarr`) | **9/9 (100 %)** `Ghosts (US) S01` *(antes `Fantasmas (2021)` daba `series=None`)* |
| PR #17: `How I Met Your Mother` S01 (`sonarr`) | **6/6 (100 %)** `How I Met Your Mother (2005) S01 ... SPANISH` |
| PR #17: `Aquí no hay quien viva` S03 (`sonarr-4k`) | **12/12 (100 %)** `No One Could Live Here (2003) S03 ... SPANISH` |
| PR #17: `Machos alfa` S01 (`sonarr-4k`) | **9/9 (100 %)** `Alpha Males (2022) S01 ... SPANISH` |
| PR #17: `Mono Malo / Bad Monkey` S01 (`sonarr`) | **11/11 (100 %)** `Bad Monkey (2024) S01 ... SPANISH` |

---

## 8. Validación técnica y posibles líneas futuras

- **Tests unitarios:** `81 passed` (cobertura de regresión para Rondas 1, 2, 3, Issue #18 y PR #17).
- **Calidad estática:** `ruff check app tests` limpio y `pyright` con `0 errors, 0 warnings`.
- **Despliegue verificado:** imagen local `ghcr.io/antaneyes/airdcpp-torznab-bridge:dev-search-tuning` desplegada y probada en `airdcpp-bridge` (`/health/live`, `/health/ready`, 0 listas parciales abiertas al terminar).
- **Ideas futuras detectadas durante la investigación:**
  - Inspección opcional de subcarpetas `CD1`/`CD2` en `MusicSearchService` cuando un álbum multidisco no tiene archivos de audio en su raíz.
  - Detección opcional de idiomas adicionales (`French`, `Japanese`, `German`, `Italian`, `Korean`) en `detect_languages` cuando aparezcan explícitos en etiquetas tipo `(es,fr)` o `(es,jp)`.
  - Exponer `MAX_QUEUE_WAIT` como variable de entorno configurable por si un hub usa intervalos anti-flood superiores a 30 s.
  - Fallback opcional de baja prioridad para buscar una temporada `N+1` escondida dentro de una carpeta etiquetada como temporada `N` con subcarpetas (p. ej. `Temporada 12` dentro de `T11`) si no hubiera fuentes limpias para `N+1`.
