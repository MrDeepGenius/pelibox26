"""Persistencia SQLite con migraciones idempotentes, upserts y consultas."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cuevana.models import Episodio, Fuente, Pelicula, Serie, TarjetaCatalogo, TipoTitulo

ESQUEMA_SQL = """
CREATE TABLE IF NOT EXISTS migraciones (
    version INTEGER PRIMARY KEY,
    aplicada_en TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS titulos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL,
    tipo TEXT NOT NULL CHECK (tipo IN ('pelicula', 'serie')),
    url TEXT NOT NULL UNIQUE,
    titulo TEXT NOT NULL,
    titulo_original TEXT,
    sinopsis TEXT,
    anio INTEGER,
    duracion TEXT,
    nota REAL,
    poster TEXT,
    tmdb_id INTEGER,
    actualizado_en TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fuentes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    titulo_id INTEGER NOT NULL REFERENCES titulos(id) ON DELETE CASCADE,
    audio TEXT NOT NULL,
    servidor TEXT NOT NULL,
    embed TEXT,
    proxy TEXT,
    token_expira_en TEXT,
    UNIQUE(titulo_id, audio, servidor)
);

CREATE TABLE IF NOT EXISTS episodios (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    serie_id INTEGER NOT NULL REFERENCES titulos(id) ON DELETE CASCADE,
    temporada INTEGER NOT NULL,
    episodio INTEGER NOT NULL,
    titulo TEXT,
    url TEXT NOT NULL,
    UNIQUE(serie_id, temporada, episodio)
);

CREATE TABLE IF NOT EXISTS ejecuciones (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    comando TEXT NOT NULL,
    iniciado_en TEXT NOT NULL,
    terminado_en TEXT,
    filas INTEGER NOT NULL DEFAULT 0,
    errores INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS interacciones (
    titulo_id INTEGER PRIMARY KEY REFERENCES titulos(id) ON DELETE CASCADE,
    likes INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS comentarios (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    titulo_id INTEGER NOT NULL REFERENCES titulos(id) ON DELETE CASCADE,
    autor TEXT NOT NULL,
    texto TEXT NOT NULL,
    creado_en TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_titulos_tipo ON titulos(tipo);
CREATE INDEX IF NOT EXISTS idx_fuentes_titulo ON fuentes(titulo_id);
CREATE INDEX IF NOT EXISTS idx_episodios_serie ON episodios(serie_id);
CREATE INDEX IF NOT EXISTS idx_comentarios_titulo ON comentarios(titulo_id);
"""


def _ahora_iso() -> str:
    """Devuelve la marca de tiempo UTC actual en formato ISO 8601."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def conectar(db_path: Path | str) -> sqlite3.Connection:
    """Abre una conexión SQLite con foreign_keys activadas y modo WAL."""
    ruta = Path(db_path)
    if str(ruta) != ":memory:":
        ruta.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(ruta), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 30000;")
    if str(ruta) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL;")
    return conn


def migrar(conn: sqlite3.Connection) -> None:
    """Aplica el esquema SQLite de forma idempotente."""
    with conn:
        conn.executescript(ESQUEMA_SQL)
        columnas = {
            fila["name"] for fila in conn.execute("PRAGMA table_info(titulos)").fetchall()
        }
        if "generos" not in columnas:
            conn.execute("ALTER TABLE titulos ADD COLUMN generos TEXT")
        conn.execute(
            "INSERT INTO migraciones (version, aplicada_en) VALUES (1, ?) "
            "ON CONFLICT(version) DO NOTHING",
            (_ahora_iso(),),
        )


def upsert_tarjeta(conn: sqlite3.Connection, tarjeta: TarjetaCatalogo) -> int:
    """Inserta o actualiza un título a partir de una tarjeta de catálogo."""
    ahora = _ahora_iso()
    with conn:
        cursor = conn.execute(
            """
            INSERT INTO titulos (slug, tipo, url, titulo, anio, poster, actualizado_en)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(url) DO UPDATE SET
                slug = excluded.slug,
                tipo = excluded.tipo,
                titulo = excluded.titulo,
                anio = COALESCE(excluded.anio, titulos.anio),
                poster = COALESCE(excluded.poster, titulos.poster),
                actualizado_en = excluded.actualizado_en
            RETURNING id
            """,
            (
                tarjeta.slug,
                tarjeta.tipo,
                tarjeta.url,
                tarjeta.titulo,
                tarjeta.anio,
                tarjeta.poster,
                ahora,
            ),
        )
        fila = cursor.fetchone()
    return int(fila["id"])


def upsert_titulo_completo(conn: sqlite3.Connection, ficha: Pelicula | Serie) -> int:
    """Inserta o actualiza la ficha completa de una película o serie."""
    ahora = _ahora_iso()
    generos_txt = ", ".join(ficha.generos) if ficha.generos else None
    with conn:
        cursor = conn.execute(
            """
            INSERT INTO titulos (
                slug, tipo, url, titulo, titulo_original, sinopsis,
                anio, duracion, nota, poster, tmdb_id, generos, actualizado_en
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(url) DO UPDATE SET
                slug = excluded.slug,
                tipo = excluded.tipo,
                titulo = excluded.titulo,
                titulo_original = COALESCE(excluded.titulo_original, titulos.titulo_original),
                sinopsis = COALESCE(excluded.sinopsis, titulos.sinopsis),
                anio = COALESCE(excluded.anio, titulos.anio),
                duracion = COALESCE(excluded.duracion, titulos.duracion),
                nota = COALESCE(excluded.nota, titulos.nota),
                poster = COALESCE(excluded.poster, titulos.poster),
                tmdb_id = COALESCE(excluded.tmdb_id, titulos.tmdb_id),
                generos = COALESCE(excluded.generos, titulos.generos),
                actualizado_en = excluded.actualizado_en
            RETURNING id
            """,
            (
                ficha.slug,
                ficha.tipo,
                ficha.url,
                ficha.titulo,
                ficha.titulo_original,
                ficha.sinopsis,
                ficha.anio,
                ficha.duracion,
                ficha.nota,
                ficha.poster,
                ficha.tmdb_id,
                generos_txt,
                ahora,
            ),
        )
        fila = cursor.fetchone()
    titulo_id = int(fila["id"])

    if isinstance(ficha, Pelicula) and ficha.fuentes:
        upsert_fuentes(conn, titulo_id, ficha.fuentes)

    if isinstance(ficha, Serie) and ficha.episodios:
        for ep in ficha.episodios:
            upsert_episodio(conn, titulo_id, ep)

    return titulo_id


def upsert_fuentes(
    conn: sqlite3.Connection, titulo_id: int, fuentes: tuple[Fuente, ...] | list[Fuente]
) -> int:
    """Inserta o actualiza fuentes de reproducción sin duplicar por (titulo_id, audio, servidor)."""
    if not fuentes:
        return 0
    with conn:
        for f in fuentes:
            conn.execute(
                """
                INSERT INTO fuentes (titulo_id, audio, servidor, embed, proxy, token_expira_en)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(titulo_id, audio, servidor) DO UPDATE SET
                    embed = COALESCE(excluded.embed, fuentes.embed),
                    proxy = COALESCE(excluded.proxy, fuentes.proxy),
                    token_expira_en = COALESCE(excluded.token_expira_en, fuentes.token_expira_en)
                """,
                (titulo_id, f.audio, f.servidor, f.embed, f.proxy, f.token_expira_en),
            )
    return len(fuentes)


def upsert_episodio(conn: sqlite3.Connection, serie_id: int, ep: Episodio) -> int:
    """Inserta o actualiza un episodio de una serie."""
    with conn:
        cursor = conn.execute(
            """
            INSERT INTO episodios (serie_id, temporada, episodio, titulo, url)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(serie_id, temporada, episodio) DO UPDATE SET
                titulo = COALESCE(excluded.titulo, episodios.titulo),
                url = excluded.url
            RETURNING id
            """,
            (serie_id, ep.temporada, ep.episodio, ep.titulo, ep.url),
        )
        fila = cursor.fetchone()
    return int(fila["id"])


def obtener_pendientes_fuentes(conn: sqlite3.Connection, limite: int) -> list[dict[str, Any]]:
    """Devuelve títulos (películas) que aún no tienen registros en la tabla fuentes."""
    filas = conn.execute(
        """
        SELECT t.id, t.slug, t.tipo, t.url, t.titulo
        FROM titulos t
        LEFT JOIN fuentes f ON f.titulo_id = t.id
        WHERE f.id IS NULL
        ORDER BY t.id ASC
        LIMIT ?
        """,
        (limite,),
    ).fetchall()
    return [dict(fila) for fila in filas]


def registrar_inicio_ejecucion(conn: sqlite3.Connection, comando: str) -> int:
    """Crea un registro de ejecución al iniciar un comando CLI."""
    with conn:
        cursor = conn.execute(
            "INSERT INTO ejecuciones (comando, iniciado_en) VALUES (?, ?) RETURNING id",
            (comando, _ahora_iso()),
        )
        fila = cursor.fetchone()
    return int(fila["id"])


def registrar_fin_ejecucion(
    conn: sqlite3.Connection, ejecucion_id: int, filas: int, errores: int
) -> None:
    """Actualiza el registro de ejecución con fecha de fin, filas procesadas y errores."""
    with conn:
        conn.execute(
            """
            UPDATE ejecuciones
            SET terminado_en = ?, filas = ?, errores = ?
            WHERE id = ?
            """,
            (_ahora_iso(), filas, errores, ejecucion_id),
        )


def obtener_estadisticas(conn: sqlite3.Connection) -> dict[str, Any]:
    """Calcula conteos por tipo, títulos con/sin fuentes, episodios y última ejecución."""
    conteos_tipo = {
        fila["tipo"]: int(fila["total"])
        for fila in conn.execute(
            "SELECT tipo, COUNT(*) AS total FROM titulos GROUP BY tipo"
        ).fetchall()
    }
    con_fuentes = int(
        conn.execute(
            "SELECT COUNT(DISTINCT titulo_id) AS total FROM fuentes"
        ).fetchone()["total"]
    )
    total_titulos = sum(conteos_tipo.values())
    total_fuentes = int(conn.execute("SELECT COUNT(*) AS total FROM fuentes").fetchone()["total"])
    total_episodios = int(
        conn.execute("SELECT COUNT(*) AS total FROM episodios").fetchone()["total"]
    )
    ultima = conn.execute(
        "SELECT comando, iniciado_en, terminado_en, filas, errores "
        "FROM ejecuciones ORDER BY id DESC LIMIT 1"
    ).fetchone()

    return {
        "peliculas": conteos_tipo.get("pelicula", 0),
        "series": conteos_tipo.get("serie", 0),
        "total_titulos": total_titulos,
        "con_fuentes": con_fuentes,
        "sin_fuentes": max(0, total_titulos - con_fuentes),
        "total_fuentes": total_fuentes,
        "total_episodios": total_episodios,
        "ultima_ejecucion": dict(ultima) if ultima is not None else None,
    }


def consultar_titulos_para_exportar(
    conn: sqlite3.Connection,
    tipo: TipoTitulo | None = None,
    con_fuentes: bool = False,
) -> list[dict[str, Any]]:
    """Consulta títulos de la BD con filtro opcional por tipo y sus fuentes asociadas."""
    if tipo is not None:
        filas = conn.execute(
            "SELECT * FROM titulos WHERE tipo = ? ORDER BY id ASC", (tipo,)
        ).fetchall()
    else:
        filas = conn.execute("SELECT * FROM titulos ORDER BY id ASC").fetchall()

    resultados = [dict(fila) for fila in filas]
    if not con_fuentes:
        return resultados

    fuentes_por_titulo: dict[int, list[dict[str, Any]]] = {}
    for f in conn.execute(
        "SELECT titulo_id, audio, servidor, embed, proxy, token_expira_en "
        "FROM fuentes ORDER BY id ASC"
    ).fetchall():
        fuentes_por_titulo.setdefault(int(f["titulo_id"]), []).append(
            {
                "audio": f["audio"],
                "servidor": f["servidor"],
                "embed": f["embed"],
                "proxy": f["proxy"],
                "token_expira_en": f["token_expira_en"],
            }
        )

    for item in resultados:
        item["fuentes"] = fuentes_por_titulo.get(int(item["id"]), [])

    return resultados
