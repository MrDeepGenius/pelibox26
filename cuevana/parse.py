"""Parsers HTML con BeautifulSoup/lxml para listados, fichas y fuentes."""

from __future__ import annotations

import base64
import json
import logging
import re
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup, Tag

from cuevana.models import Episodio, Fuente, Pelicula, Serie, TarjetaCatalogo, TipoTitulo

logger = logging.getLogger("cuevana.parse")

_RE_TMDB = re.compile(r"(?:tmdb=|/movie/|/tv/)(\d+)")


def _extraer_slug(url: str) -> str:
    """Obtiene el último segmento no vacío de la ruta de una URL."""
    ruta = urlparse(url).path.strip("/")
    if not ruta:
        return ""
    return ruta.split("/")[-1]


def _parsear_anio_texto(texto: str | None) -> int | None:
    """Convierte a entero un año de 4 dígitos si es válido."""
    if not texto:
        return None
    limpio = texto.strip()
    if limpio.isdigit() and len(limpio) == 4:
        return int(limpio)
    return None


def _texto_h1_limpio(soup: BeautifulSoup) -> str | None:
    """Extrae el texto de h1.title excluyendo la insignia de puntuación span.voteav."""
    h1 = soup.select_one("h1.title") or soup.select_one("h1")
    if h1 is None:
        return None
    clon = BeautifulSoup(str(h1), "lxml").find("h1")
    if clon is None:
        return h1.get_text(strip=True) or None
    for badge in clon.select("span.voteav"):
        badge.decompose()
    texto = clon.get_text(" ", strip=True)
    return texto or None


def _extraer_json_ld(soup: BeautifulSoup, tipos_objetivo: tuple[str, ...]) -> dict[str, object]:
    """Busca el primer bloque JSON-LD que coincida con alguno de los @type indicados."""
    for script in soup.select('script[type="application/ld+json"]'):
        contenido = script.get_text(strip=True)
        if not contenido:
            continue
        try:
            datos = json.loads(contenido)
        except json.JSONDecodeError:
            continue
        if isinstance(datos, dict) and datos.get("@type") in tipos_objetivo:
            return datos
    return {}


def _extraer_anio_y_duracion(soup: BeautifulSoup) -> tuple[int | None, str | None]:
    """Extrae año de estreno y duración desde los bloques .subtitle de la ficha."""
    anio: int | None = None
    duracion: str | None = None
    for sub in soup.select(".subtitle"):
        etiqueta = sub.get_text(" ", strip=True).lower()
        padre = sub.parent
        if padre is None:
            continue
        texto_padre = padre.get_text(" ", strip=True)
        if "año" in etiqueta and anio is None:
            for token in texto_padre.split():
                posible = _parsear_anio_texto(token)
                if posible is not None:
                    anio = posible
                    break
        elif "dura" in etiqueta and duracion is None:
            sub_texto = sub.get_text(" ", strip=True)
            valor = texto_padre.replace(sub_texto, "", 1).strip(" :|-")
            if valor:
                duracion = valor
    return anio, duracion


def decodificar_base64_url(valor_b64: str) -> str | None:
    """Decodifica una cadena base64 (con o sin padding '=') a una URL UTF-8."""
    limpio = valor_b64.strip()
    if not limpio:
        return None
    padding = "=" * (-len(limpio) % 4)
    candidato = limpio + padding
    try:
        if "-" in candidato or "_" in candidato:
            crudo = base64.urlsafe_b64decode(candidato.encode("ascii"))
        else:
            crudo = base64.b64decode(candidato.encode("ascii"))
        texto = crudo.decode("utf-8").strip()
        return texto or None
    except Exception:
        return None


def extraer_tmdb_id(url_embed: str | None) -> int | None:
    """Extrae el identificador numérico de TMDB desde una URL de embed decodificada."""
    if not url_embed:
        return None
    coincidencia = _RE_TMDB.search(url_embed)
    if coincidencia:
        return int(coincidencia.group(1))
    return None


_CLAVE_TOKEN = b"a45f04ce-2394-47c3-b718-0ecd97ce51d6"
_SERVIDORES_TOKEN = {
    "1": "https://lkhjerbhye3wikhoduh5xiczuvd.lol/v/",
    "2": "https://filemoon.sx/e/",
    "3": "https://vibuxer.com/e/",
    "4": "https://dood.li/e/",
}


def decodificar_token_proxy(token: str) -> str | None:
    """Decodifica el parámetro ?token= del proxy hacia la URL directa del reproductor."""
    limpio = token.strip()
    if len(limpio) < 2:
        return None
    base_srv = _SERVIDORES_TOKEN.get(limpio[0])
    if base_srv is None:
        return None
    cuerpo = limpio[1:]
    padding = "=" * (-len(cuerpo) % 4)
    try:
        crudo = base64.b64decode((cuerpo + padding).encode("ascii"))
        descifrado = bytes(
            b ^ _CLAVE_TOKEN[i % len(_CLAVE_TOKEN)] for i, b in enumerate(crudo)
        ).decode("utf-8")
        return f"{base_srv}{descifrado}"
    except Exception:
        return None


def decodificar_proxy(proxy_url: str) -> tuple[str | None, int | None]:
    """Decodifica ?v= o ?token= de un enlace proxy y extrae su TMDB ID si existe."""
    if not proxy_url:
        return None, None
    consulta = parse_qs(urlparse(proxy_url).query)
    valores_v = consulta.get("v")
    if valores_v:
        embed = decodificar_base64_url(valores_v[0])
        return embed, extraer_tmdb_id(embed)
    valores_token = consulta.get("token")
    if valores_token:
        embed = decodificar_token_proxy(valores_token[0])
        return embed, extraer_tmdb_id(embed)
    return None, None


def _extraer_nombre_audio(tab_item: Tag) -> str:
    """Obtiene el nombre del audio desde .tab-item-name sin incluir el subtexto de calidad."""
    cont_audio = tab_item.select_one(".tab-item-name")
    if cont_audio is None:
        return "Desconocido"
    texto_directo = cont_audio.find(string=True, recursive=False)
    if texto_directo and str(texto_directo).strip():
        return str(texto_directo).strip()
    completo = cont_audio.get_text(" ", strip=True)
    return completo or "Desconocido"


def parsear_fuentes(soup: BeautifulSoup) -> tuple[list[Fuente], int | None]:
    """Extrae todas las fuentes de reproducción agrupadas por pestaña de audio."""
    fuentes: list[Fuente] = []
    tmdb_encontrado: int | None = None
    vistos: set[tuple[str, str]] = set()

    for tab in soup.select("li.tab-video-item"):
        audio = _extraer_nombre_audio(tab)
        for item_srv in tab.select("li[data-server]"):
            proxy = str(item_srv.get("data-server") or "").strip()
            if not proxy:
                continue
            primer_span = item_srv.select_one("span")
            servidor = (
                primer_span.get_text(strip=True)
                if primer_span is not None
                else item_srv.get_text(" ", strip=True)
            )
            if not servidor:
                servidor = "Servidor"

            clave = (audio, servidor)
            if clave in vistos:
                continue
            vistos.add(clave)

            embed, tmdb_id = decodificar_proxy(proxy)
            if tmdb_encontrado is None and tmdb_id is not None:
                tmdb_encontrado = tmdb_id

            fuentes.append(
                Fuente(
                    audio=audio,
                    servidor=servidor,
                    embed=embed,
                    proxy=proxy,
                    token_expira_en=None,
                )
            )

    return fuentes, tmdb_encontrado


def parsear_listado(html: str, base_url: str) -> list[TarjetaCatalogo]:
    """Parsea las tarjetas div.movie-item de un listado de catálogo o búsqueda."""
    soup = BeautifulSoup(html, "lxml")
    tarjetas: list[TarjetaCatalogo] = []

    for card in soup.select("div.movie-item"):
        enlace = (
            card.select_one('a[href*="/pelicula/"]')
            or card.select_one('a[href*="/serie/"]')
            or card.select_one("a[href]")
        )
        if enlace is None:
            continue
        href = str(enlace.get("href") or "").strip()
        if not href:
            continue
        url = urljoin(base_url, href)
        tipo: TipoTitulo = "serie" if "/serie/" in url else "pelicula"
        slug = _extraer_slug(url)
        if not slug:
            continue

        p_titulo = card.select_one(".item-detail p")
        titulo = p_titulo.get_text(strip=True) if p_titulo is not None else slug

        span_anio = card.select_one("span.year")
        anio = _parsear_anio_texto(span_anio.get_text(strip=True) if span_anio else None)

        img = card.select_one("img.poster") or card.select_one("img")
        poster = None
        if img is not None:
            src = img.get("src") or img.get("data-src")
            if src:
                poster = urljoin(base_url, str(src).strip())

        tarjetas.append(
            TarjetaCatalogo(
                slug=slug,
                tipo=tipo,
                url=url,
                titulo=titulo,
                anio=anio,
                poster=poster,
            )
        )

    return tarjetas


def _extraer_actores_y_nota(
    json_ld: dict[str, object], soup: BeautifulSoup
) -> tuple[tuple[str, ...], float | None]:
    """Extrae lista de actores y puntuación desde JSON-LD o insignia HTML."""
    actores_raw = json_ld.get("actor")
    actores: list[str] = []
    if isinstance(actores_raw, list):
        for actor in actores_raw:
            if isinstance(actor, dict) and actor.get("name"):
                actores.append(str(actor["name"]).strip())

    nota: float | None = None
    rating_raw = json_ld.get("aggregateRating")
    if isinstance(rating_raw, dict) and rating_raw.get("ratingValue") is not None:
        try:
            nota = float(str(rating_raw["ratingValue"]))
        except ValueError:
            nota = None

    if nota is None:
        badge = soup.select_one("span.voteav")
        if badge is not None:
            try:
                nota = float(badge.get_text(strip=True))
            except ValueError:
                nota = None

    return tuple(actores), nota


def parsear_ficha_pelicula(html: str, url: str) -> Pelicula:
    """Parsea la ficha completa de una película y sus fuentes de reproducción."""
    soup = BeautifulSoup(html, "lxml")
    json_ld = _extraer_json_ld(soup, ("Movie",))

    titulo = _texto_h1_limpio(soup) or str(json_ld.get("name") or _extraer_slug(url))
    sinopsis = str(json_ld.get("description")).strip() if json_ld.get("description") else None
    actores, nota = _extraer_actores_y_nota(json_ld, soup)
    anio, duracion = _extraer_anio_y_duracion(soup)

    img = soup.select_one("figure img[src]")
    poster = str(img.get("src")).strip() if img and img.get("src") else None

    generos = tuple(
        g.get_text(strip=True) for g in soup.select("a.jump-link") if g.get_text(strip=True)
    )
    fuentes, tmdb_id = parsear_fuentes(soup)

    return Pelicula(
        slug=_extraer_slug(url),
        url=url,
        titulo=titulo,
        sinopsis=sinopsis,
        anio=anio,
        duracion=duracion,
        nota=nota,
        poster=poster,
        tmdb_id=tmdb_id,
        generos=generos,
        actores=actores,
        fuentes=tuple(fuentes),
    )


def parsear_ficha_serie(html: str, url: str) -> Serie:
    """Parsea la ficha de una serie y sus enlaces de temporadas."""
    soup = BeautifulSoup(html, "lxml")
    json_ld = _extraer_json_ld(soup, ("TVSeries", "Movie"))

    titulo = _texto_h1_limpio(soup) or str(json_ld.get("name") or _extraer_slug(url))
    sinopsis = str(json_ld.get("description")).strip() if json_ld.get("description") else None
    actores, nota = _extraer_actores_y_nota(json_ld, soup)
    anio, duracion = _extraer_anio_y_duracion(soup)

    img = soup.select_one("figure img[src]")
    poster = str(img.get("src")).strip() if img and img.get("src") else None

    generos = tuple(
        g.get_text(strip=True) for g in soup.select("a.jump-link") if g.get_text(strip=True)
    )

    temporadas_urls: list[str] = []
    vistas_temp: set[str] = set()
    for enlace in soup.select('a[href*="/temporada-"]'):
        href = str(enlace.get("href") or "").strip()
        if not href:
            continue
        abs_url = urljoin(url, href)
        if abs_url not in vistas_temp:
            vistas_temp.add(abs_url)
            temporadas_urls.append(abs_url)

    episodios_directos = parsear_temporada(html, url)

    return Serie(
        slug=_extraer_slug(url),
        url=url,
        titulo=titulo,
        sinopsis=sinopsis,
        anio=anio,
        duracion=duracion,
        nota=nota,
        poster=poster,
        generos=generos,
        actores=actores,
        temporadas_urls=tuple(temporadas_urls),
        episodios=tuple(episodios_directos),
    )


def _extraer_num_temporada_episodio(url: str) -> tuple[int, int] | None:
    """Extrae (temporada, episodio) desde una URL tipo .../episodio-1x10."""
    marcador = "episodio-"
    if marcador not in url:
        return None
    cola = url.split(marcador, 1)[1].split("/", 1)[0].split("?", 1)[0]
    if "x" not in cola:
        return None
    parte_t, parte_e = cola.split("x", 1)
    if parte_t.isdigit() and parte_e.isdigit():
        return int(parte_t), int(parte_e)
    return None


def parsear_temporada(html: str, base_url: str) -> list[Episodio]:
    """Extrae los enlaces de episodios listados en una página de temporada."""
    soup = BeautifulSoup(html, "lxml")
    episodios: list[Episodio] = []
    vistos: set[tuple[int, int]] = set()

    for enlace in soup.select('a[href*="/episodio-"]'):
        href = str(enlace.get("href") or "").strip()
        if not href:
            continue
        abs_url = urljoin(base_url, href)
        nums = _extraer_num_temporada_episodio(abs_url)
        if nums is None or nums in vistos:
            continue
        vistos.add(nums)
        temp, ep = nums
        titulo = enlace.get_text(" ", strip=True) or None
        episodios.append(Episodio(temporada=temp, episodio=ep, url=abs_url, titulo=titulo))

    return episodios


def parsear_ficha_episodio(html: str, url: str) -> Episodio:
    """Parsea la ficha de un episodio concreto y sus fuentes de reproducción."""
    soup = BeautifulSoup(html, "lxml")
    nums = _extraer_num_temporada_episodio(url)
    temporada, num_episodio = nums if nums is not None else (1, 1)
    titulo = _texto_h1_limpio(soup)
    fuentes, tmdb_id = parsear_fuentes(soup)

    return Episodio(
        temporada=temporada,
        episodio=num_episodio,
        url=url,
        titulo=titulo,
        tmdb_id=tmdb_id,
        fuentes=tuple(fuentes),
    )
