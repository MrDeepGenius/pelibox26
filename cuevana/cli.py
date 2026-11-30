"""Interfaz de línea de comandos (CLI) con Typer y Rich para el scraper."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode

import typer
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.table import Table

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from cuevana.config import Configuracion, configurar_logging, obtener_configuracion
from cuevana.db import (
    conectar,
    migrar,
    obtener_estadisticas,
    obtener_pendientes_fuentes,
    registrar_fin_ejecucion,
    registrar_inicio_ejecucion,
    upsert_episodio,
    upsert_tarjeta,
    upsert_titulo_completo,
)
from cuevana.export import exportar_datos
from cuevana.http import ClienteHTTP
from cuevana.models import Episodio, TipoTitulo
from cuevana.parse import (
    parsear_ficha_episodio,
    parsear_ficha_pelicula,
    parsear_ficha_serie,
    parsear_listado,
    parsear_temporada,
)

app = typer.Typer(
    name="scrape",
    help="Scraper CLI para el catálogo de Cuevana (películas, series, episodios y fuentes).",
    no_args_is_help=True,
)
consola = Console()
logger = logging.getLogger("cuevana.cli")


def _iniciar_entorno(verbose: bool) -> Configuracion:
    """Carga configuración e inicializa el logging rotativo."""
    cfg = obtener_configuracion()
    configurar_logging(cfg.log_path, verbose=verbose)
    return cfg


def _normalizar_url_ficha(objetivo: str, base_url: str, tipo: TipoTitulo) -> tuple[str, TipoTitulo]:
    """Convierte un slug o URL en una URL absoluta y determina su tipo."""
    limpio = objetivo.strip()
    if limpio.startswith(("http://", "https://")):
        tipo_detectado: TipoTitulo = "serie" if "/serie/" in limpio else tipo
        return limpio, tipo_detectado
    ruta_tipo = "serie" if tipo == "serie" else "pelicula"
    slug = limpio.lstrip("/")
    if slug.startswith(("pelicula/", "serie/")):
        return f"{base_url}/{slug}", ("serie" if slug.startswith("serie/") else "pelicula")
    return f"{base_url}/{ruta_tipo}/{slug}", tipo


def _construir_url_catalogo(
    base_url: str,
    tipo: TipoTitulo,
    pagina: int,
    genero: str | None = None,
    ano: int | None = None,
    orden: str | None = None,
) -> str:
    """Construye la URL de catálogo usando el parámetro real de paginación `page`."""
    ruta = "/series" if tipo == "serie" else "/peliculas"
    params: dict[str, str | int] = {"page": pagina}
    if genero:
        params["genero"] = genero
    if ano is not None:
        params["ano"] = ano
    if orden:
        params["orden"] = orden
    return f"{base_url}{ruta}?{urlencode(params)}"


@app.callback()
def main(
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Activa nivel de log DEBUG en logs/scrape.log."),
    ] = False,
) -> None:
    """Configura el entorno global antes de ejecutar cualquier subcomando."""
    _iniciar_entorno(verbose)


@app.command("catalogo")
def cmd_catalogo(
    tipo: Annotated[
        TipoTitulo, typer.Option(help="Tipo de catálogo: pelicula o serie.")
    ] = "pelicula",
    desde: Annotated[int, typer.Option(min=1, help="Página inicial.")] = 1,
    hasta: Annotated[int | None, typer.Option(min=1, help="Página final inclusive.")] = None,
    genero: Annotated[str | None, typer.Option(help="Filtro por género.")] = None,
    ano: Annotated[int | None, typer.Option(help="Filtro por año.")] = None,
    orden: Annotated[
        str | None,
        typer.Option(help="Orden: tendencias, recientes o populares."),
    ] = None,
    max_paginas: Annotated[
        int | None, typer.Option(min=1, help="Límite máximo de páginas a recorrer.")
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Log detallado.")] = False,
) -> None:
    """Recorre páginas del catálogo y persiste cada tarjeta en SQLite."""
    cfg = _iniciar_entorno(verbose)
    limite_hasta = hasta
    if max_paginas is not None:
        tope_por_max = desde + max_paginas - 1
        limite_hasta = min(limite_hasta, tope_por_max) if limite_hasta is not None else tope_por_max
    if limite_hasta is None:
        limite_hasta = desde

    conn = conectar(cfg.db_path)
    migrar(conn)
    ejecucion_id = registrar_inicio_ejecucion(conn, f"catalogo --tipo {tipo}")

    vistas_urls: set[str] = set()
    total_filas = 0
    total_errores = 0
    paginas_procesadas = 0

    try:
        with ClienteHTTP(cfg) as cliente, Progress(
            SpinnerColumn("line"),
            TextColumn("[progress.description]{task.description}"),
            console=consola,
        ) as progreso:
            tarea = progreso.add_task("Scrapeando catálogo...", total=None)
            for pagina in range(desde, limite_hasta + 1):
                url = _construir_url_catalogo(
                    cfg.base_url, tipo, pagina, genero=genero, ano=ano, orden=orden
                )
                progreso.update(tarea, description=f"Descargando página {pagina}...")
                try:
                    html = cliente.obtener_html(url)
                    tarjetas = parsear_listado(html, cfg.base_url)
                except Exception as exc:
                    logger.exception("Error procesando página %s (%s): %s", pagina, url, exc)
                    total_errores += 1
                    continue

                nuevas = [t for t in tarjetas if t.url not in vistas_urls]
                if not tarjetas or not nuevas:
                    logger.info("Fin de catálogo en página %s (sin tarjetas nuevas).", pagina)
                    break

                for tarjeta in nuevas:
                    vistas_urls.add(tarjeta.url)
                    upsert_tarjeta(conn, tarjeta)
                    total_filas += 1

                paginas_procesadas += 1
    finally:
        registrar_fin_ejecucion(conn, ejecucion_id, total_filas, total_errores)
        conn.close()

    tabla = Table(title="Resumen de catálogo")
    tabla.add_column("Métrica", style="cyan")
    tabla.add_column("Valor", style="green")
    tabla.add_row("Tipo", tipo)
    tabla.add_row("Páginas procesadas", str(paginas_procesadas))
    tabla.add_row("Tarjetas guardadas/actualizadas", str(total_filas))
    tabla.add_row("Errores", str(total_errores))
    consola.print(tabla)


@app.command("buscar")
def cmd_buscar(
    termino: Annotated[str, typer.Argument(help="Término de búsqueda.")],
    max_paginas: Annotated[int, typer.Option(min=1, help="Máximo de páginas a recorrer.")] = 3,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Log detallado.")] = False,
) -> None:
    """Busca títulos en /explorar?s= y los persiste en SQLite."""
    cfg = _iniciar_entorno(verbose)
    conn = conectar(cfg.db_path)
    migrar(conn)
    ejecucion_id = registrar_inicio_ejecucion(conn, f"buscar {termino}")

    vistas_urls: set[str] = set()
    total_filas = 0
    total_errores = 0

    try:
        with ClienteHTTP(cfg) as cliente:
            for pagina in range(1, max_paginas + 1):
                params = urlencode({"s": termino, "page": pagina})
                url = f"{cfg.base_url}/explorar?{params}"
                try:
                    html = cliente.obtener_html(url)
                    tarjetas = parsear_listado(html, cfg.base_url)
                except Exception as exc:
                    logger.exception("Error buscando '%s' página %s: %s", termino, pagina, exc)
                    total_errores += 1
                    continue

                nuevas = [t for t in tarjetas if t.url not in vistas_urls]
                if not tarjetas or not nuevas:
                    break

                for tarjeta in nuevas:
                    vistas_urls.add(tarjeta.url)
                    upsert_tarjeta(conn, tarjeta)
                    total_filas += 1
    finally:
        registrar_fin_ejecucion(conn, ejecucion_id, total_filas, total_errores)
        conn.close()

    consola.print(
        f"[green]Búsqueda '{termino}' completada:[/green] "
        f"{total_filas} tarjetas procesadas, {total_errores} errores."
    )


def _scrapear_y_guardar_ficha(
    cliente: ClienteHTTP,
    conn: object,
    url: str,
    tipo: TipoTitulo,
) -> tuple[int, int]:
    """Descarga, parsea y persiste una ficha (película o serie con sus episodios)."""
    import sqlite3

    assert isinstance(conn, sqlite3.Connection)
    html = cliente.obtener_html(url)

    if tipo == "pelicula":
        pelicula = parsear_ficha_pelicula(html, url)
        upsert_titulo_completo(conn, pelicula)
        return len(pelicula.fuentes), 0

    serie = parsear_ficha_serie(html, url)
    serie_id = upsert_titulo_completo(conn, serie)
    episodios_totales: list[Episodio] = list(serie.episodios)
    errores = 0

    for temp_url in serie.temporadas_urls:
        try:
            html_temp = cliente.obtener_html(temp_url)
            episodios_totales.extend(parsear_temporada(html_temp, temp_url))
        except Exception as exc:
            logger.exception("Error obteniendo temporada %s: %s", temp_url, exc)
            errores += 1

    for ep in episodios_totales:
        try:
            html_ep = cliente.obtener_html(ep.url)
            ep_completo = parsear_ficha_episodio(html_ep, ep.url)
            upsert_episodio(conn, serie_id, ep_completo)
        except Exception as exc:
            logger.exception("Error obteniendo episodio %s: %s", ep.url, exc)
            upsert_episodio(conn, serie_id, ep)
            errores += 1

    return len(episodios_totales), errores


@app.command("ficha")
def cmd_ficha(
    objetivo: Annotated[str, typer.Argument(help="URL completa o slug de la ficha.")],
    tipo: Annotated[TipoTitulo, typer.Option(help="Tipo: pelicula o serie.")] = "pelicula",
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Log detallado.")] = False,
) -> None:
    """Extrae metadatos y fuentes de una ficha de película o serie."""
    cfg = _iniciar_entorno(verbose)
    url, tipo_real = _normalizar_url_ficha(objetivo, cfg.base_url, tipo)

    conn = conectar(cfg.db_path)
    migrar(conn)
    ejecucion_id = registrar_inicio_ejecucion(conn, f"ficha {url}")

    filas = 0
    errores = 0
    items_detalle = 0
    try:
        with ClienteHTTP(cfg) as cliente:
            items_detalle, errores = _scrapear_y_guardar_ficha(cliente, conn, url, tipo_real)
            filas = 1
    except Exception as exc:
        logger.exception("Error fatal en ficha %s: %s", url, exc)
        errores += 1
        consola.print(f"[red]Error al procesar ficha {url}:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    finally:
        registrar_fin_ejecucion(conn, ejecucion_id, filas, errores)
        conn.close()

    etiqueta = "fuentes" if tipo_real == "pelicula" else "episodios"
    consola.print(
        f"[green]Ficha guardada:[/green] {url} "
        f"({items_detalle} {etiqueta}, {errores} errores)."
    )


@app.command("fuentes")
def cmd_fuentes(
    pendientes: Annotated[
        int,
        typer.Option("--pendientes", min=1, help="Cantidad de títulos sin fuentes a completar."),
    ] = 10,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Log detallado.")] = False,
) -> None:
    """Completa fuentes para títulos que aún no tienen registros en `fuentes`."""
    cfg = _iniciar_entorno(verbose)
    conn = conectar(cfg.db_path)
    migrar(conn)
    ejecucion_id = registrar_inicio_ejecucion(conn, f"fuentes --pendientes {pendientes}")

    lista = obtener_pendientes_fuentes(conn, pendientes)
    procesados = 0
    errores = 0

    try:
        with ClienteHTTP(cfg) as cliente:
            for item in lista:
                url = str(item["url"])
                tipo: TipoTitulo = "serie" if item["tipo"] == "serie" else "pelicula"
                try:
                    _, err_ficha = _scrapear_y_guardar_ficha(cliente, conn, url, tipo)
                    procesados += 1
                    errores += err_ficha
                except Exception as exc:
                    logger.exception("Error completando fuentes para %s: %s", url, exc)
                    errores += 1
    finally:
        registrar_fin_ejecucion(conn, ejecucion_id, procesados, errores)
        conn.close()

    consola.print(
        f"[green]Fuentes completadas:[/green] {procesados} títulos procesados, {errores} errores."
    )


@app.command("export")
def cmd_export(
    formato: Annotated[str, typer.Option(help="Formato de salida: json o csv.")] = "json",
    salida: Annotated[
        Path | None, typer.Option(help="Ruta del archivo de salida.")
    ] = None,
    tipo: Annotated[
        TipoTitulo | None, typer.Option(help="Filtrar por pelicula o serie.")
    ] = None,
    con_fuentes: Annotated[
        bool, typer.Option("--con-fuentes", help="Incluir las fuentes de reproducción.")
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Log detallado.")] = False,
) -> None:
    """Exporta los datos almacenados en SQLite a JSON o CSV."""
    cfg = _iniciar_entorno(verbose)
    fmt = formato.lower().strip()
    if fmt not in ("json", "csv"):
        consola.print("[red]Formato inválido. Usa 'json' o 'csv'.[/red]")
        raise typer.Exit(code=2)

    ruta_salida = salida or Path(f"export.{fmt}")
    conn = conectar(cfg.db_path)
    migrar(conn)
    try:
        total = exportar_datos(
            conn,
            formato=fmt,  # type: ignore[arg-type]
            salida=ruta_salida,
            tipo=tipo,
            con_fuentes=con_fuentes,
        )
    finally:
        conn.close()

    consola.print(f"[green]Exportados {total} registros[/green] en {ruta_salida}")


@app.command("stats")
def cmd_stats(
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Log detallado.")] = False,
) -> None:
    """Muestra conteos de la base de datos y la última ejecución registrada."""
    cfg = _iniciar_entorno(verbose)
    conn = conectar(cfg.db_path)
    migrar(conn)
    try:
        datos = obtener_estadisticas(conn)
    finally:
        conn.close()

    tabla = Table(title="Estadísticas de Cuevana SQLite")
    tabla.add_column("Indicador", style="cyan")
    tabla.add_column("Valor", style="bold green")
    tabla.add_row("Películas", str(datos["peliculas"]))
    tabla.add_row("Series", str(datos["series"]))
    tabla.add_row("Total títulos", str(datos["total_titulos"]))
    tabla.add_row("Títulos con fuentes", str(datos["con_fuentes"]))
    tabla.add_row("Títulos sin fuentes", str(datos["sin_fuentes"]))
    tabla.add_row("Total fuentes", str(datos["total_fuentes"]))
    tabla.add_row("Total episodios", str(datos["total_episodios"]))

    ultima = datos["ultima_ejecucion"]
    if ultima:
        resumen_ej = (
            f"{ultima['comando']} | {ultima['iniciado_en']} "
            f"(filas={ultima['filas']}, errores={ultima['errores']})"
        )
    else:
        resumen_ej = "Sin ejecuciones registradas"
    tabla.add_row("Última ejecución", resumen_ej)
    consola.print(tabla)


if __name__ == "__main__":
    app()
