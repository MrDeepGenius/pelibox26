"""
auto_sync.py — Escáner automático de novedades de Cuevana.

Corre en un hilo de fondo. Cada X minutos escanea las primeras
páginas de /peliculas y /series buscando URLs que no estén en la DB.
Para cada URL nueva descarga la ficha completa con fuentes.

Expone:
  - iniciar_autosync(conn_factory, cfg) → arranca el hilo
  - estado_sync()                       → dict con el estado actual
  - ejecutar_sync_ahora()               → fuerza un ciclo inmediato
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Callable

from cuevana.config import Configuracion
from cuevana.db import conectar, migrar, upsert_titulo_completo, upsert_tarjeta, upsert_episodio
from cuevana.http import ClienteHTTP
from cuevana.parse import (
    parsear_listado,
    parsear_ficha_pelicula,
    parsear_ficha_serie,
    parsear_temporada,
    parsear_ficha_episodio,
)
from cuevana.models import Episodio

logger = logging.getLogger("cuevana.autosync")

# ── Estado global del autosync ────────────────────────────────────────────
@dataclass
class _SyncEstado:
    corriendo: bool = False
    ultimo_inicio: str = ""
    ultimo_fin: str = ""
    ultimo_resultado: str = "Sin ejecutar"
    nuevos_en_ultimo_ciclo: int = 0
    total_agregados: int = 0
    total_errores: int = 0
    historial: list[dict] = field(default_factory=list)   # últimos 20 ciclos

_estado = _SyncEstado()
_lock   = threading.Lock()
_evento_forzar = threading.Event()   # se activa para forzar ciclo inmediato
_hilo: threading.Thread | None = None

INTERVALO_NORMAL_SEG = 15 * 60    # 15 minutos entre ciclos
PAGINAS_PELICULAS    = 3           # cuántas páginas de /peliculas escanear
PAGINAS_SERIES       = 3           # cuántas páginas de /series escanear


# ── Helpers ───────────────────────────────────────────────────────────────
def _ahora_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def _urls_en_db(conn: sqlite3.Connection) -> set[str]:
    """Devuelve el set de todas las URLs ya en la tabla titulos."""
    rows = conn.execute("SELECT url FROM titulos WHERE url IS NOT NULL").fetchall()
    return {r[0] for r in rows}


def _scrapear_ficha(cliente: ClienteHTTP, conn: sqlite3.Connection,
                    url: str, tipo: str) -> tuple[int, int]:
    """
    Descarga y guarda la ficha completa de una película o serie.
    Devuelve (fuentes_guardadas, errores).
    """
    html = cliente.obtener_html(url)

    if tipo == "pelicula":
        pelicula = parsear_ficha_pelicula(html, url)
        upsert_titulo_completo(conn, pelicula)
        return len(pelicula.fuentes), 0

    # Serie
    serie = parsear_ficha_serie(html, url)
    serie_id = upsert_titulo_completo(conn, serie)
    episodios_totales: list[Episodio] = list(serie.episodios)
    errores = 0

    for temp_url in serie.temporadas_urls:
        try:
            html_temp = cliente.obtener_html(temp_url)
            episodios_totales.extend(parsear_temporada(html_temp, temp_url))
        except Exception as exc:
            logger.warning("Error temporada %s: %s", temp_url, exc)
            errores += 1

    for ep in episodios_totales:
        try:
            html_ep = cliente.obtener_html(ep.url)
            ep_completo = parsear_ficha_episodio(html_ep, ep.url)
            upsert_episodio(conn, serie_id, ep_completo)
        except Exception as exc:
            logger.warning("Error episodio %s: %s", ep.url, exc)
            upsert_episodio(conn, serie_id, ep)
            errores += 1

    return len(episodios_totales), errores


def _un_ciclo(cfg: Configuracion) -> dict:
    """
    Ejecuta un ciclo completo de escaneo.
    Devuelve un resumen del ciclo.
    """
    inicio = _ahora_iso()
    nuevos = 0
    errores = 0
    detalles: list[str] = []

    conn = conectar(cfg.db_path)
    migrar(conn)

    try:
        urls_existentes = _urls_en_db(conn)

        with ClienteHTTP(cfg) as cliente:
            for tipo, paginas in (("pelicula", PAGINAS_PELICULAS), ("serie", PAGINAS_SERIES)):
                ruta = "/series" if tipo == "serie" else "/peliculas"
                urls_nuevas: list[tuple[str, str]] = []

                # 1) Escanear listado y detectar URLs nuevas
                for pagina in range(1, paginas + 1):
                    url_listado = f"{cfg.base_url}{ruta}?page={pagina}"
                    try:
                        html = cliente.obtener_html(url_listado)
                        tarjetas = parsear_listado(html, cfg.base_url)
                    except Exception as exc:
                        logger.warning("Error escaneando %s: %s", url_listado, exc)
                        errores += 1
                        continue

                    if not tarjetas:
                        break

                    for t in tarjetas:
                        if t.url and t.url not in urls_existentes:
                            urls_nuevas.append((t.url, tipo))
                            urls_existentes.add(t.url)   # no repetir en próximas páginas
                            # Guardar la tarjeta básica de inmediato
                            try:
                                upsert_tarjeta(conn, t)
                            except Exception:
                                pass

                # 2) Para cada URL nueva, bajar la ficha completa
                for url_ficha, tipo_ficha in urls_nuevas:
                    try:
                        f, e = _scrapear_ficha(cliente, conn, url_ficha, tipo_ficha)
                        nuevos += 1
                        errores += e
                        detalles.append(f"[{tipo_ficha}] {url_ficha} → {f} fuentes")
                        logger.info("Nuevo contenido agregado: %s (%s fuentes)", url_ficha, f)
                    except Exception as exc:
                        logger.warning("Error descargando ficha %s: %s", url_ficha, exc)
                        errores += 1

    finally:
        conn.close()

    fin = _ahora_iso()
    return {
        "inicio": inicio,
        "fin": fin,
        "nuevos": nuevos,
        "errores": errores,
        "detalles": detalles[-10:],   # últimos 10 para no crecer indefinidamente
    }


# ── Hilo principal ────────────────────────────────────────────────────────
def _loop_autosync(cfg: Configuracion) -> None:
    """Hilo que corre indefinidamente, durmiendo entre ciclos."""
    logger.info("AutoSync iniciado (intervalo: %d min)", INTERVALO_NORMAL_SEG // 60)

    while True:
        with _lock:
            _estado.corriendo = True
            _estado.ultimo_inicio = _ahora_iso()

        try:
            resultado = _un_ciclo(cfg)
        except Exception as exc:
            logger.exception("Error inesperado en ciclo autosync: %s", exc)
            resultado = {
                "inicio": _ahora_iso(), "fin": _ahora_iso(),
                "nuevos": 0, "errores": 1,
                "detalles": [f"Error crítico: {exc}"]
            }

        with _lock:
            _estado.corriendo = False
            _estado.ultimo_fin = resultado["fin"]
            _estado.nuevos_en_ultimo_ciclo = resultado["nuevos"]
            _estado.total_agregados += resultado["nuevos"]
            _estado.total_errores   += resultado["errores"]
            msg = (f"{resultado['nuevos']} nuevos · {resultado['errores']} errores"
                   f" · {resultado['fin']}")
            _estado.ultimo_resultado = msg
            _estado.historial.insert(0, resultado)
            if len(_estado.historial) > 20:
                _estado.historial.pop()

        if resultado["nuevos"] > 0:
            # Invalidar cachés del servidor principal
            _invalidar_caches()

        # Esperar hasta el próximo ciclo, o hasta que se fuerce uno
        _evento_forzar.clear()
        _evento_forzar.wait(timeout=INTERVALO_NORMAL_SEG)


def _invalidar_caches() -> None:
    """Intenta invalidar los cachés del app.py si está importado."""
    try:
        import app as _app
        _app._SECCIONES_CACHE = None
        _app._HERO_CACHE = None
        if hasattr(_app, "_EXTRAS_CACHE"):
            _app._EXTRAS_CACHE.clear()
        if hasattr(_app, "_LOGO_CACHE"):
            _app._LOGO_CACHE.clear()
    except Exception:
        pass


# ── API pública ───────────────────────────────────────────────────────────
def iniciar_autosync(cfg: Configuracion) -> None:
    """Arranca el hilo de autosync. Llamar una sola vez al iniciar app.py."""
    global _hilo
    if _hilo and _hilo.is_alive():
        return
    _hilo = threading.Thread(
        target=_loop_autosync,
        args=(cfg,),
        name="AutoSync",
        daemon=True,
    )
    _hilo.start()
    logger.info("Hilo AutoSync arrancado (PID de daemon).")


def ejecutar_sync_ahora() -> None:
    """Fuerza que el próximo ciclo se ejecute inmediatamente."""
    _evento_forzar.set()


def estado_sync() -> dict:
    """Devuelve el estado actual del autosync (thread-safe)."""
    with _lock:
        return {
            "corriendo": _estado.corriendo,
            "ultimo_inicio": _estado.ultimo_inicio,
            "ultimo_fin": _estado.ultimo_fin,
            "ultimo_resultado": _estado.ultimo_resultado,
            "nuevos_en_ultimo_ciclo": _estado.nuevos_en_ultimo_ciclo,
            "total_agregados": _estado.total_agregados,
            "total_errores": _estado.total_errores,
            "intervalo_minutos": INTERVALO_NORMAL_SEG // 60,
            "paginas_peliculas": PAGINAS_PELICULAS,
            "paginas_series": PAGINAS_SERIES,
            "historial": list(_estado.historial[:5]),
        }
