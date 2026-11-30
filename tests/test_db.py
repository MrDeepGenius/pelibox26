"""Tests de persistencia SQLite, idempotencia de migración, upserts y exportación."""

from __future__ import annotations

import json
from pathlib import Path

from cuevana.db import (
    conectar,
    migrar,
    obtener_estadisticas,
    obtener_pendientes_fuentes,
    upsert_tarjeta,
    upsert_titulo_completo,
)
from cuevana.export import exportar_datos
from cuevana.models import Fuente, Pelicula, TarjetaCatalogo


def test_migracion_idempotente() -> None:
    """Ejecutar migrar() múltiples veces no falla ni duplica registros de migración."""
    conn = conectar(":memory:")
    migrar(conn)
    migrar(conn)
    migrar(conn)

    filas = conn.execute("SELECT COUNT(*) AS total FROM migraciones").fetchone()
    assert int(filas["total"]) == 1
    conn.close()


def test_upsert_sin_duplicados() -> None:
    """Reinsertar tarjetas y fichas completas actualiza sin duplicar filas."""
    conn = conectar(":memory:")
    migrar(conn)

    tarjeta = TarjetaCatalogo(
        slug="pelicula-prueba",
        tipo="pelicula",
        url="https://cuevana3v.pro/pelicula/pelicula-prueba",
        titulo="Película Prueba",
        anio=2024,
        poster="https://image.tmdb.org/p.jpg",
    )
    id1 = upsert_tarjeta(conn, tarjeta)
    id2 = upsert_tarjeta(conn, tarjeta)
    assert id1 == id2

    ficha = Pelicula(
        slug="pelicula-prueba",
        url="https://cuevana3v.pro/pelicula/pelicula-prueba",
        titulo="Película Prueba HD",
        sinopsis="Sinopsis de prueba",
        anio=2024,
        duracion="1h 40m",
        nota=7.5,
        tmdb_id=12345,
        fuentes=(
            Fuente(
                audio="Subtitulado",
                servidor="Servidor A",
                embed="https://vsembed.ru/embed/movie?tmdb=12345",
                proxy="https://proxy/?v=abc",
            ),
        ),
    )
    id3 = upsert_titulo_completo(conn, ficha)
    id4 = upsert_titulo_completo(conn, ficha)
    assert id3 == id1 == id4

    total_titulos = conn.execute("SELECT COUNT(*) AS c FROM titulos").fetchone()["c"]
    total_fuentes = conn.execute("SELECT COUNT(*) AS c FROM fuentes").fetchone()["c"]
    assert total_titulos == 1
    assert total_fuentes == 1

    # Re-upsert de tarjeta no debe borrar sinopsis ni tmdb_id existentes
    upsert_tarjeta(conn, tarjeta)
    fila = conn.execute("SELECT sinopsis, tmdb_id FROM titulos WHERE id = ?", (id1,)).fetchone()
    assert fila["sinopsis"] == "Sinopsis de prueba"
    assert fila["tmdb_id"] == 12345
    conn.close()


def test_pendientes_stats_y_export(tmp_path: Path) -> None:
    """Verifica consulta de pendientes, estadísticas y exportación a JSON/CSV."""
    conn = conectar(":memory:")
    migrar(conn)

    upsert_tarjeta(
        conn,
        TarjetaCatalogo(
            slug="sin-fuentes",
            tipo="pelicula",
            url="https://cuevana3v.pro/pelicula/sin-fuentes",
            titulo="Sin Fuentes",
        ),
    )
    upsert_titulo_completo(
        conn,
        Pelicula(
            slug="con-fuentes",
            url="https://cuevana3v.pro/pelicula/con-fuentes",
            titulo="Con Fuentes",
            fuentes=(
                Fuente(
                    audio="Latino",
                    servidor="Servidor B",
                    embed="https://player.videasy.net/movie/999",
                ),
            ),
        ),
    )

    pendientes = obtener_pendientes_fuentes(conn, limite=10)
    assert len(pendientes) == 1
    assert pendientes[0]["slug"] == "sin-fuentes"

    stats = obtener_estadisticas(conn)
    assert stats["peliculas"] == 2
    assert stats["con_fuentes"] == 1
    assert stats["sin_fuentes"] == 1

    ruta_json = tmp_path / "salida.json"
    exportados_json = exportar_datos(conn, "json", ruta_json, con_fuentes=True)
    assert exportados_json == 2
    contenido = json.loads(ruta_json.read_text(encoding="utf-8"))
    assert len(contenido) == 2

    ruta_csv = tmp_path / "salida.csv"
    exportados_csv = exportar_datos(conn, "csv", ruta_csv, tipo="pelicula", con_fuentes=False)
    assert exportados_csv == 2
    assert ruta_csv.exists()
    conn.close()
