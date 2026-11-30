"""Configuración global, rutas y logging rotativo del scraper."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path


@dataclass(frozen=True, slots=True)
class Configuracion:
    """Parámetros de configuración del scraper cargados desde entorno."""

    base_url: str
    db_path: Path
    log_path: Path
    timeout_segundos: float = 30.0
    rate_limit_segundos: float = 1.5
    max_concurrencia: int = 4
    accept_language: str = "es-ES,es;q=0.9"
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
    impersonates: tuple[str, ...] = ("chrome", "chrome120", "chrome110", "edge101")


def obtener_configuracion() -> Configuracion:
    """Construye la configuración leyendo variables de entorno."""
    base_url = os.environ.get("CUEVANA_BASE", "https://cuevana3v.pro").strip().rstrip("/")
    db_path = Path(os.environ.get("CUEVANA_DB", "data/cuevana.db"))
    log_path = Path(os.environ.get("CUEVANA_LOG", "logs/scrape.log"))
    rate_limit = float(os.environ.get("CUEVANA_RATE_LIMIT", "1.5"))
    max_conc = int(os.environ.get("CUEVANA_MAX_CONCURRENCIA", "4"))
    return Configuracion(
        base_url=base_url,
        db_path=db_path,
        log_path=log_path,
        rate_limit_segundos=rate_limit,
        max_concurrencia=max_conc,
    )


def configurar_logging(log_path: Path, verbose: bool = False) -> logging.Logger:
    """Configura el logger con rotación en archivo y sin salida por stdout."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("cuevana")
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.propagate = False

    # Evitar duplicar handlers si se llama varias veces en la misma sesión
    if logger.handlers:
        for handler in logger.handlers:
            handler.setLevel(logging.DEBUG if verbose else logging.INFO)
        return logger

    manejador_archivo = RotatingFileHandler(
        log_path,
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    manejador_archivo.setLevel(logging.DEBUG if verbose else logging.INFO)
    formato = logging.Formatter(
        "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    manejador_archivo.setFormatter(formato)
    logger.addHandler(manejador_archivo)
    return logger
