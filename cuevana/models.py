"""Modelos de datos tipados para películas, series, episodios y fuentes."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

TipoTitulo = Literal["pelicula", "serie"]


@dataclass(frozen=True, slots=True)
class Fuente:
    """Fuente de reproducción asociada a una película o episodio."""

    audio: str
    servidor: str
    embed: str | None = None
    proxy: str | None = None
    token_expira_en: str | None = None


@dataclass(frozen=True, slots=True)
class TarjetaCatalogo:
    """Elemento resumido extraído de un listado paginado o búsqueda."""

    slug: str
    tipo: TipoTitulo
    url: str
    titulo: str
    anio: int | None = None
    poster: str | None = None


@dataclass(frozen=True, slots=True)
class Episodio:
    """Episodio perteneciente a una temporada de una serie."""

    temporada: int
    episodio: int
    url: str
    titulo: str | None = None
    tmdb_id: int | None = None
    fuentes: tuple[Fuente, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class Pelicula:
    """Ficha completa de una película."""

    slug: str
    url: str
    titulo: str
    tipo: Literal["pelicula"] = "pelicula"
    titulo_original: str | None = None
    sinopsis: str | None = None
    anio: int | None = None
    duracion: str | None = None
    nota: float | None = None
    poster: str | None = None
    tmdb_id: int | None = None
    generos: tuple[str, ...] = field(default_factory=tuple)
    actores: tuple[str, ...] = field(default_factory=tuple)
    fuentes: tuple[Fuente, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class Serie:
    """Ficha completa de una serie con enlaces de temporadas y episodios."""

    slug: str
    url: str
    titulo: str
    tipo: Literal["serie"] = "serie"
    titulo_original: str | None = None
    sinopsis: str | None = None
    anio: int | None = None
    duracion: str | None = None
    nota: float | None = None
    poster: str | None = None
    tmdb_id: int | None = None
    generos: tuple[str, ...] = field(default_factory=tuple)
    actores: tuple[str, ...] = field(default_factory=tuple)
    temporadas_urls: tuple[str, ...] = field(default_factory=tuple)
    episodios: tuple[Episodio, ...] = field(default_factory=tuple)
