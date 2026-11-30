# Cuevana Scraper CLI

Herramienta CLI en Python 3.12 para extraer catálogo, fichas, episodios y fuentes de reproducción desde `https://cuevana3v.pro`, persistiendo los datos en SQLite con exportación a JSON y CSV.

> [!IMPORTANT]
> **Cambio frecuente de dominio:** este tipo de sitios rota de dominio periódicamente. Puedes sobrescribir la URL base sin modificar código mediante la variable de entorno `CUEVANA_BASE` (por defecto `https://cuevana3v.pro`).

## Instalación

Requiere Python 3.12+ y [`uv`](https://docs.astral.sh/uv/).

```bash
uv venv --python 3.12
uv pip install -e .
```

Variables de entorno opcionales:
- `CUEVANA_BASE`: URL base del sitio (por defecto `https://cuevana3v.pro`).
- `CUEVANA_DB`: Ruta a la base de datos SQLite (por defecto `data/cuevana.db`).
- `CUEVANA_LOG`: Ruta del log rotativo (por defecto `logs/scrape.log`).
- `CUEVANA_RATE_LIMIT`: Segundos mínimos entre peticiones (por defecto `1.5`).
- `CUEVANA_MAX_CONCURRENCIA`: Concurrencia máxima (por defecto `4`).

## Uso de la CLI

### 1. Scrapear catálogo paginado
```bash
uv run scrape catalogo --tipo pelicula --desde 1 --hasta 2
uv run scrape catalogo --tipo serie --desde 1 --max-paginas 3 --orden recientes
```

### 2. Buscar por término
```bash
uv run scrape buscar "navidad" --max-paginas 2
```

### 3. Extraer ficha completa (película o serie)
```bash
uv run scrape ficha https://cuevana3v.pro/pelicula/una-navidad-para-escribir-y-amar
uv run scrape ficha a-la-deriva-2 --tipo serie
```

### 4. Completar fuentes pendientes
```bash
uv run scrape fuentes --pendientes 10
```

### 5. Exportar datos desde SQLite
```bash
uv run scrape export --formato json --salida catalogo.json --con-fuentes
uv run scrape export --formato csv --salida peliculas.csv --tipo pelicula
```

### 6. Ver estadísticas
```bash
uv run scrape stats
```

Añade `--verbose` (`-v`) en cualquier comando para registrar trazas `DEBUG` en `logs/scrape.log`.

## Tabla de selectores (verificados en Fase 0)

| Elemento | Selector / Mecanismo | Notas de verificación DOM |
| :--- | :--- | :--- |
| Paginación | Query `?page=N` | El parámetro `?pagina=N` es ignorado por el backend; el paginador real usa `page=N`. Páginas fuera de rango devuelven 0 tarjetas. |
| Tarjetas listado | `div.movie-item` | 18 tarjetas por página en `/peliculas` y `/series`; 24 en `/explorar?s=`. |
| Enlace tarjeta | `a[href*="/pelicula/"]`, `a[href*="/serie/"]` | URL absoluta al detalle del título. |
| Título tarjeta | `.item-detail p` | Texto del título. |
| Año tarjeta | `span.year` | En películas es un año de 4 dígitos; en series muestra `"1 Temporada"`, por lo que solo se parsea si son 4 dígitos. |
| Póster tarjeta | `img.poster` (`src`) | URL de imagen TMDB. |
| Metadatos JSON-LD | `script[type="application/ld+json"]` | `@type: Movie` / `@type: TVSeries` (`name`, `description`, `actor[]`, `aggregateRating.ratingValue`). |
| Título ficha | `h1.title` | Incluye `<span class="voteav">`; se remueve ese hijo antes de extraer el texto. |
| Póster / Géneros | `figure img[src]`, `a.jump-link` | Póster principal y etiquetas de género. |
| Año / Duración ficha | `.subtitle` + elemento padre | Se buscan encabezados `.subtitle` de `"Año de estreno"` y `"Duración"`. |
| Temporadas / Episodios | `a[href*="/temporada-"]`, `a[href*="/episodio-"]` | La ficha de serie enlaza temporadas; cada temporada lista `episodio-TxE`. |
| Pestañas de audio | `li.tab-video-item` -> `.tab-item-name` | Se toma solo el nodo de texto directo para excluir el subtexto de calidad (`Calidad • HD`). |
| Servidores y embeds | `li[data-server]` -> primer `<span>` | `data-server` apunta a `tungtungsahur.cuevana3v.pro/?v=<base64>` (se decodifica añadiendo padding `=` y se extrae TMDB ID con `(?:tmdb=|/movie/|/tv/)(\d+)`) o `?token=...`. |

## Transporte HTTP y Fallback

El transporte principal es `curl_cffi` (`impersonate="chrome"`) para evitar bloqueos TLS/Cloudflare, con rotación automática de perfiles ante `403`/`503` o desafíos `"Just a moment"`/`"cf-challenge"`, y reintentos exponenciales vía `tenacity` (3 intentos, 1→4 s con jitter).

Como fallback documentado en `cuevana/http.py` existe `obtener_html_fallback_requests()` usando `requests` estándar para entornos donde `curl_cffi` no esté disponible (aunque `requests` no imita huellas TLS de Chrome y puede ser bloqueado por Cloudflare).

## Tests

```bash
uv run pytest
```
Los tests en `tests/test_parse.py` y `tests/test_db.py` corren completamente offline usando los HTML reales congelados en `tests/fixtures/`.
