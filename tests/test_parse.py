"""Tests unitarios de parseo HTML sobre fixtures reales sin acceso a red."""

from __future__ import annotations

from pathlib import Path

from cuevana.parse import (
    decodificar_base64_url,
    decodificar_proxy,
    extraer_tmdb_id,
    parsear_ficha_episodio,
    parsear_ficha_pelicula,
    parsear_listado,
)

FIXTURES = Path(__file__).parent / "fixtures"


def test_parsear_listado_conteo_y_campos() -> None:
    """Verifica conteo de tarjetas y extracción de título, año y póster."""
    html = (FIXTURES / "peliculas_p1.html").read_text(encoding="utf-8")
    tarjetas = parsear_listado(html, "https://cuevana3v.pro")

    assert len(tarjetas) == 18
    primera = tarjetas[0]
    assert primera.slug == "una-navidad-para-escribir-y-amar"
    assert primera.tipo == "pelicula"
    assert primera.titulo == "Una Navidad para escribir y amar"
    assert primera.anio == 2024
    assert primera.poster is not None
    assert primera.poster.startswith("https://image.tmdb.org/")


def test_parsear_ficha_pelicula_json_ld_y_fuentes() -> None:
    """Verifica parseo completo de ficha de película, JSON-LD y fuentes."""
    html = (FIXTURES / "ficha_pelicula.html").read_text(encoding="utf-8")
    url = "https://cuevana3v.pro/pelicula/una-navidad-para-escribir-y-amar"
    pelicula = parsear_ficha_pelicula(html, url)

    assert pelicula.titulo == "Una Navidad para escribir y amar"
    assert pelicula.sinopsis is not None
    assert "novelista" in pelicula.sinopsis
    assert pelicula.anio == 2024
    assert pelicula.duracion is not None and "1h 25m" in pelicula.duracion
    assert pelicula.nota == 6.1
    assert "Sasha Pieterse" in pelicula.actores
    assert "Romance" in pelicula.generos
    assert pelicula.tmdb_id == 1377267
    assert len(pelicula.fuentes) == 6

    audios = {f.audio for f in pelicula.fuentes}
    assert "Subtitulado" in audios
    assert "Multilenguaje [CC]" in audios

    embeds = [f.embed for f in pelicula.fuentes if f.embed]
    assert len(embeds) >= 3
    assert any("vsembed.ru" in e for e in embeds)


def test_parsear_ficha_episodio() -> None:
    """Verifica parseo de episodio, temporada/número y extracción de TMDB ID."""
    html = (FIXTURES / "ficha_episodio.html").read_text(encoding="utf-8")
    url = "https://cuevana3v.pro/serie/a-la-deriva-2/episodio-1x10"
    ep = parsear_ficha_episodio(html, url)

    assert ep.temporada == 1
    assert ep.episodio == 10
    assert ep.tmdb_id == 301389
    assert len(ep.fuentes) == 6
    assert any(f.embed and "tmdb=301389" in f.embed for f in ep.fuentes)


def test_decodificacion_base64_con_y_sin_padding() -> None:
    """Comprueba decodificación base64 con padding completo y truncado sin '='."""
    # "https://player.videasy.net/movie/1377267" -> termina en ==
    con_padding = "aHR0cHM6Ly9wbGF5ZXIudmlkZWFzeS5uZXQvbW92aWUvMTM3NzI2Nw=="
    sin_padding = con_padding.rstrip("=")

    assert decodificar_base64_url(con_padding) == "https://player.videasy.net/movie/1377267"
    assert decodificar_base64_url(sin_padding) == "https://player.videasy.net/movie/1377267"

    proxy_sin_padding = f"https://tungtungsahur.cuevana3v.pro/?v={sin_padding}"
    embed, tmdb_id = decodificar_proxy(proxy_sin_padding)
    assert embed == "https://player.videasy.net/movie/1377267"
    assert tmdb_id == 1377267


def test_extraer_tmdb_id() -> None:
    """Comprueba la extracción del TMDB ID desde distintos formatos de URL."""
    assert extraer_tmdb_id("https://vsembed.ru/embed/movie?tmdb=1377267&ds_lang=es") == 1377267
    assert extraer_tmdb_id("https://vidlink.pro/movie/987654?autoplay=true") == 987654
    assert extraer_tmdb_id("https://vsembed.ru/embed/tv?tmdb=301389&season=1") == 301389
    assert extraer_tmdb_id("https://sin-id.example.com/watch") is None
    assert extraer_tmdb_id(None) is None
