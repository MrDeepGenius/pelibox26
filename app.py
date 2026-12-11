"""Servidor web local con proxy HLS para reproducir películas y series sin publicidad."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from dataclasses import replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urljoin, urlparse

from bs4 import BeautifulSoup
from curl_cffi import requests as curl_requests

from cuevana.config import Configuracion, configurar_logging, obtener_configuracion
from cuevana.db import (
    conectar,
    migrar,
    upsert_episodio,
    upsert_titulo_completo,
)
from cuevana.http import ClienteHTTP
from cuevana.parse import (
    decodificar_proxy,
    parsear_ficha_episodio,
    parsear_ficha_pelicula,
    parsear_ficha_serie,
    parsear_temporada,
)

from cuevana.auto_sync import iniciar_autosync, ejecutar_sync_ahora, estado_sync

logger = logging.getLogger("cuevana.web")
INDEX_HTML = Path(__file__).parent / "web" / "index.html"
LOGO_PNG = Path(__file__).parent / "web" / "logo.png"

_RE_PACKER = re.compile(
    r"eval\(function\(p,a,c,k,e,d\)\{.*?\}\('(.*?)',(\d+),(\d+),'(.*?)'\.split\('\|'\)",
    re.DOTALL,
)
_RE_M3U8 = re.compile(r"https?://[^\s'\"<>]+\.m3u8[^\s'\"<>]*")
_RE_URI_ATTR = re.compile(r'URI="([^"]+)"')
_RE_TMDB_PNG = re.compile(r"https://image\.tmdb\.org/t/p/[^\s'\"]+\.png")
_RE_BACKDROP = re.compile(r"/t/p/w1920_and_h800_multi_faces([^\s'\")]+)")

_TLS_LOCAL = threading.local()
_STREAM_CACHE: dict[str, tuple[float, str]] = {}
_LOGO_CACHE: dict[int, str | None] = {}
_EXTRAS_CACHE: dict[tuple[int, str], dict[str, Any]] = {}
_HERO_CACHE: tuple[float, list[dict[str, Any]]] | None = None
_SECCIONES_CACHE: tuple[float, list[dict[str, Any]]] | None = None
_VIEWERS_LIVE: dict[int, dict[str, float]] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL_SEG = 600.0
_VIEWER_TTL_SEG = 45.0

# ── Autenticación Admin ───────────────────────────────────────────────────
# Credenciales hasheadas (SHA-256). Cambialas en producción.
# Usuario: admin | Contraseña: pelibox2024
_ADMIN_USER_HASH = hashlib.sha256(b"admin").hexdigest()
_ADMIN_PASS_HASH = hashlib.sha256(b"pelibox2024").hexdigest()
_ADMIN_SESSIONS: dict[str, float] = {}   # token → timestamp
_ADMIN_SESSION_TTL = 3600 * 8            # 8 horas
_ADMIN_LOCK = threading.Lock()
ADMIN_HTML = Path(__file__).parent / "web" / "admin.html"


def _admin_session_valid(token: str) -> bool:
    with _ADMIN_LOCK:
        ts = _ADMIN_SESSIONS.get(token)
        if ts is None:
            return False
        if time.monotonic() - ts > _ADMIN_SESSION_TTL:
            del _ADMIN_SESSIONS[token]
            return False
        _ADMIN_SESSIONS[token] = time.monotonic()   # renovar
        return True


def _admin_login(usuario: str, contrasena: str) -> str | None:
    """Verifica credenciales y devuelve token de sesión o None."""
    u_ok = hmac.compare_digest(hashlib.sha256(usuario.encode()).hexdigest(), _ADMIN_USER_HASH)
    p_ok = hmac.compare_digest(hashlib.sha256(contrasena.encode()).hexdigest(), _ADMIN_PASS_HASH)
    if u_ok and p_ok:
        token = secrets.token_hex(32)
        with _ADMIN_LOCK:
            _ADMIN_SESSIONS[token] = time.monotonic()
        return token
    return None


def _admin_get_token(handler: Any) -> str:
    """Extrae el token de sesión del header Authorization o cookie."""
    auth = handler.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:].strip()
    # También acepta cookie
    cookie = handler.headers.get("Cookie", "")
    for part in cookie.split(";"):
        k, _, v = part.strip().partition("=")
        if k.strip() == "pb_admin":
            return v.strip()
    return ""


def _registrar_viendo(titulo_id: int, sid: str) -> int:
    """Registra latido de espectador activo y devuelve cuántos ven el título ahora."""
    ahora = time.monotonic()
    with _CACHE_LOCK:
        mapa = _VIEWERS_LIVE.setdefault(titulo_id, {})
        if sid:
            mapa[sid] = ahora
        expirados = [k for k, ts in mapa.items() if (ahora - ts) > _VIEWER_TTL_SEG]
        for k in expirados:
            del mapa[k]
        return max(1, len(mapa))


def _obtener_interacciones(conn: Any, titulo_id: int) -> tuple[int, list[dict[str, Any]]]:
    """Obtiene cantidad de Me gusta y lista de comentarios de un título."""
    fila_like = conn.execute(
        "SELECT likes FROM interacciones WHERE titulo_id = ?", (titulo_id,)
    ).fetchone()
    likes = int(fila_like["likes"]) if fila_like else 0
    comentarios = [
        dict(c)
        for c in conn.execute(
            "SELECT id, autor, texto, creado_en FROM comentarios "
            "WHERE titulo_id = ? ORDER BY id DESC LIMIT 100",
            (titulo_id,),
        ).fetchall()
    ]
    return likes, comentarios


def _dar_like(titulo_id: int) -> int:
    """Incrementa el contador de Me gusta en SQLite y devuelve el nuevo total."""
    cfg = _config_interactiva()
    conn = conectar(cfg.db_path)
    migrar(conn)
    try:
        with conn:
            cursor = conn.execute(
                """
                INSERT INTO interacciones (titulo_id, likes)
                VALUES (?, 1)
                ON CONFLICT(titulo_id) DO UPDATE SET likes = interacciones.likes + 1
                RETURNING likes
                """,
                (titulo_id,),
            )
            fila = cursor.fetchone()
        return int(fila["likes"])
    finally:
        conn.close()


def _agregar_comentario(titulo_id: int, autor: str, texto: str) -> list[dict[str, Any]]:
    """Guarda un comentario nuevo en SQLite y devuelve la lista actualizada."""
    from datetime import UTC, datetime

    cfg = _config_interactiva()
    conn = conectar(cfg.db_path)
    migrar(conn)
    try:
        ahora = datetime.now(UTC).isoformat(timespec="seconds")
        with conn:
            conn.execute(
                "INSERT INTO comentarios (titulo_id, autor, texto, creado_en) VALUES (?, ?, ?, ?)",
                (titulo_id, autor[:40], texto[:500], ahora),
            )
        _, comentarios = _obtener_interacciones(conn, titulo_id)
        return comentarios
    finally:
        conn.close()


def _sesion_hls() -> curl_requests.Session:
    """Devuelve una sesión curl_cffi persistente por hilo para reutilizar conexiones TLS."""
    sesion = getattr(_TLS_LOCAL, "sesion", None)
    if sesion is None:
        sesion = curl_requests.Session()
        _TLS_LOCAL.sesion = sesion
    return sesion


def _config_interactiva() -> Configuracion:
    """Configuración sin espera de rate-limit para clics interactivos en la web."""
    return replace(obtener_configuracion(), rate_limit_segundos=0.0)


def _desempacar_packer(html: str) -> str:
    """Desempaca bloques JS ofuscados con Dean Edwards Packer."""
    coincidencia = _RE_PACKER.search(html)
    if not coincidencia:
        return ""
    p, a_str, c_str, k_str = coincidencia.groups()
    a, c = int(a_str), int(c_str)
    k = k_str.split("|")
    alfabeto = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"

    def base_n(num: int) -> str:
        if num == 0:
            return "0"
        digitos: list[str] = []
        while num:
            digitos.append(alfabeto[num % a])
            num //= a
        return "".join(reversed(digitos))

    tabla = {base_n(i): (k[i] if i < len(k) and k[i] else base_n(i)) for i in range(c)}
    return re.sub(r"\b\w+\b", lambda m: tabla.get(m.group(0), m.group(0)), p)


def _resolver_m3u8(embed_url: str) -> str | None:
    """Extrae la URL directa .m3u8 desde un servidor de video compatible (con caché)."""
    ahora = time.monotonic()
    with _CACHE_LOCK:
        cacheado = _STREAM_CACHE.get(embed_url)
        if cacheado and (ahora - cacheado[0]) < _CACHE_TTL_SEG:
            return cacheado[1]

    resp = _sesion_hls().get(
        embed_url,
        headers={"Referer": "https://tungtungsahur.cuevana3v.pro/"},
        impersonate="chrome",
        timeout=8,
    )
    if resp.status_code >= 400:
        return None

    m3u8s = _RE_M3U8.findall(resp.text)
    encontrado: str | None = str(m3u8s[0]) if m3u8s else None
    if encontrado is None:
        desempacado = _desempacar_packer(resp.text)
        if desempacado:
            m3u8s = _RE_M3U8.findall(desempacado)
            if m3u8s:
                encontrado = str(m3u8s[0])

    if encontrado is not None:
        with _CACHE_LOCK:
            _STREAM_CACHE[embed_url] = (ahora, encontrado)
    return encontrado


def _reescribir_m3u8(contenido: str, base_url: str, referer: str) -> str:
    """Reescribe playlists y claves por proxy; segmentos .ts van directo al CDN."""
    lineas_nuevas: list[str] = []
    ref_q = quote(referer, safe="")
    for linea in contenido.splitlines():
        limpia = linea.strip()
        if not limpia:
            lineas_nuevas.append(linea)
            continue
        if limpia.startswith("#"):
            if 'URI="' in linea:
                def _reemplazar_uri(m: re.Match[str]) -> str:
                    abs_u = urljoin(base_url, m.group(1))
                    return f'URI="/api/hls?url={quote(abs_u, safe="")}&ref={ref_q}"'
                lineas_nuevas.append(_RE_URI_ATTR.sub(_reemplazar_uri, linea))
            else:
                lineas_nuevas.append(linea)
            continue
        abs_url = urljoin(base_url, limpia)
        # Todos los segmentos y sub-playlists pasan por el proxy para evitar CORS
        lineas_nuevas.append(f"/api/hls?url={quote(abs_url, safe='')}&ref={ref_q}")
    return "\n".join(lineas_nuevas)


_TMDB_BEARER = os.environ.get(
    "TMDB_BEARER",
    "eyJhbGciOiJIUzI1NiJ9.eyJhdWQiOiJmZGFmZTRhYjk2YjM0ZmFjYTEwMWI4ZTVlNTc0ZGQ2MyIsIm5iZiI6"
    "MTU1MTIzOTUwOS4yNjgsInN1YiI6IjVjNzYwOTU1MGUwYTI2MGI1MjFjMzY0OSIsInNjb3BlcyI6WyJhcGlfcm"
    "VhZCJdLCJ2ZXJzaW9uIjoxfQ.x9adJe0TsiyoShdYiSiAk4RfLa5TzZoSaJhK_FWGw4s"
)
_TMDB_API_HDRS = {"Authorization": f"Bearer {_TMDB_BEARER}", "accept": "application/json"}
_TMDB_API_BASE = "https://api.themoviedb.org/3"


def _obtener_logo_tmdb(tmdb_id: int, tipo: str = "pelicula") -> str | None:
    """Obtiene el logo PNG transparente oficial desde la API de TMDB."""
    cache_key = (tmdb_id, tipo)
    with _CACHE_LOCK:
        if cache_key in _LOGO_CACHE:
            return _LOGO_CACHE[cache_key]  # type: ignore[index]

    ruta_tipo = "tv" if tipo == "serie" else "movie"
    logo: str | None = None

    for lang in ("es", "en", "null"):
        url = f"{_TMDB_API_BASE}/{ruta_tipo}/{tmdb_id}/images?include_image_language={lang}"
        try:
            resp = _sesion_hls().get(url, headers=_TMDB_API_HDRS, timeout=8)
            if resp.status_code == 200:
                data = resp.json()
                logos = data.get("logos", [])
                # Preferir PNG
                pngs = [l for l in logos if str(l.get("file_path", "")).endswith(".png")]
                elegido = pngs[0] if pngs else (logos[0] if logos else None)
                if elegido:
                    logo = f"https://image.tmdb.org/t/p/w500{elegido['file_path']}"
                    break
        except Exception as exc:
            logger.debug("No se pudo obtener logo TMDB %s (%s): %s", tmdb_id, lang, exc)

    with _CACHE_LOCK:
        _LOGO_CACHE[cache_key] = logo  # type: ignore[index]
    return logo


def _obtener_extras_tmdb(tmdb_id: int, tipo: str) -> dict[str, Any]:
    """Obtiene backdrop original, tráiler YouTube y elenco con fotos desde TMDB."""
    clave = (tmdb_id, tipo)
    with _CACHE_LOCK:
        if clave in _EXTRAS_CACHE:
            return _EXTRAS_CACHE[clave]

    ruta_tipo = "tv" if tipo == "serie" else "movie"
    extras: dict[str, Any] = {
        "backdrop": None,
        "trailer_yt": None,
        "actores": [],
        "logo_png": _obtener_logo_tmdb(tmdb_id, tipo),
    }
    try:
        # Detalles principales con append_to_response para traer todo en 1 request
        url = (
            f"{_TMDB_API_BASE}/{ruta_tipo}/{tmdb_id}"
            f"?language=es-MX&append_to_response=videos,credits"
        )
        resp = _sesion_hls().get(url, headers=_TMDB_API_HDRS, timeout=10)
        if resp.status_code == 200:
            data = resp.json()

            # Backdrop
            bp = data.get("backdrop_path")
            if bp:
                extras["backdrop"] = f"https://image.tmdb.org/t/p/original{bp}"

            # Trailer de YouTube
            videos = data.get("videos", {}).get("results", [])
            trailer = next(
                (v for v in videos if v.get("type") == "Trailer" and v.get("site") == "YouTube"),
                None,
            )
            if trailer:
                extras["trailer_yt"] = trailer["key"]

            # Actores
            cast = data.get("credits", {}).get("cast", [])[:12]
            actores: list[dict[str, str | None]] = []
            for a in cast:
                foto = (
                    f"https://image.tmdb.org/t/p/w185{a['profile_path']}"
                    if a.get("profile_path")
                    else None
                )
                actores.append({
                    "nombre": a.get("name", ""),
                    "personaje": a.get("character", ""),
                    "foto": foto,
                })
            extras["actores"] = actores
    except Exception as exc:
        logger.debug("No se pudieron obtener extras TMDB %s: %s", tmdb_id, exc)

    with _CACHE_LOCK:
        _EXTRAS_CACHE[clave] = extras
    return extras


def _obtener_similares(conn: Any, datos: dict[str, Any]) -> list[dict[str, Any]]:
    """Busca hasta 12 títulos similares en SQLite por género o año."""
    tipo = str(datos.get("tipo") or "pelicula")
    titulo_id = int(datos["id"])
    generos = str(datos.get("generos") or "").strip()
    primer_genero = generos.split(",")[0].strip() if generos else ""
    anio = datos.get("anio")

    if primer_genero:
        filas = conn.execute(
            """
            SELECT id, titulo, anio, poster, tipo
            FROM titulos
            WHERE tipo = ? AND id != ? AND poster IS NOT NULL AND generos LIKE ?
            ORDER BY id DESC LIMIT 12
            """,
            (tipo, titulo_id, f"%{primer_genero}%"),
        ).fetchall()
        if len(filas) >= 6:
            return [dict(f) for f in filas]

    if anio:
        filas = conn.execute(
            """
            SELECT id, titulo, anio, poster, tipo
            FROM titulos
            WHERE tipo = ? AND id != ? AND poster IS NOT NULL AND anio = ?
            ORDER BY id DESC LIMIT 12
            """,
            (tipo, titulo_id, anio),
        ).fetchall()
        if filas:
            return [dict(f) for f in filas]

    filas = conn.execute(
        """
        SELECT id, titulo, anio, poster, tipo
        FROM titulos
        WHERE tipo = ? AND id != ? AND poster IS NOT NULL
        ORDER BY id DESC LIMIT 12
        """,
        (tipo, titulo_id),
    ).fetchall()
    return [dict(f) for f in filas]


def _buscar_catalogo(
    query: str,
    tipo: str = "",
    genero: str = "",
    anio: str = "",
    orden: str = "relevancia",
    limite: int = 40,
    offset: int = 0,
) -> dict[str, Any]:
    """
    Búsqueda inteligente con FTS5 + fallback LIKE.
    Soporta: títulos parciales, errores ortográficos, géneros, años.
    """
    import unicodedata, re as _re

    def _normalizar(texto: str) -> str:
        """Elimina tildes y pasa a minúsculas."""
        nfkd = unicodedata.normalize("NFKD", texto.lower())
        return "".join(c for c in nfkd if not unicodedata.combining(c))

    def _fts_escape(q: str) -> str:
        """Convierte la query en una expresión FTS5 con prefijos."""
        tokens = _re.sub(r'[^\w\s]', ' ', q).split()
        if not tokens:
            return ""
        # Cada token como prefijo para soportar palabras incompletas
        return " ".join(f"{t}*" for t in tokens if len(t) >= 2)

    cfg = obtener_configuracion()
    conn = conectar(cfg.db_path)
    migrar(conn)

    q = query.strip()
    resultados: list[dict[str, Any]] = []
    total = 0

    try:
        # Construir filtros SQL adicionales
        filtros_extra = []
        params_extra: list[Any] = []
        if tipo:
            filtros_extra.append("t.tipo = ?")
            params_extra.append(tipo)
        if genero:
            filtros_extra.append("t.generos LIKE ?")
            params_extra.append(f"%{genero}%")
        if anio:
            filtros_extra.append("t.anio = ?")
            params_extra.append(int(anio))

        where_extra = (" AND " + " AND ".join(filtros_extra)) if filtros_extra else ""

        # Mapeo de orden
        order_map = {
            "relevancia": "rank",
            "nota": "t.nota DESC NULLS LAST",
            "anio_desc": "t.anio DESC NULLS LAST",
            "anio_asc": "t.anio ASC NULLS LAST",
            "az": "t.titulo ASC",
            "za": "t.titulo DESC",
        }
        order_sql = order_map.get(orden, "rank")

        if q:
            fts_q = _fts_escape(q)

            if fts_q:
                # Estrategia 1: FTS5 sobre título, título original y sinopsis
                try:
                    sql_fts = f"""
                        SELECT
                            t.id, t.tipo, t.titulo, t.titulo_original,
                            t.anio, t.poster, t.nota, t.generos, t.sinopsis, t.backdrop,
                            f.rank AS rank
                        FROM titulos_fts f
                        JOIN titulos t ON t.id = f.id
                        WHERE titulos_fts MATCH ?
                        {where_extra}
                        AND t.poster IS NOT NULL
                        ORDER BY {order_sql}
                        LIMIT ? OFFSET ?
                    """
                    rows = conn.execute(sql_fts, [fts_q] + params_extra + [limite, offset]).fetchall()
                    resultados = [dict(r) for r in rows]

                    # Count
                    sql_count = f"""
                        SELECT COUNT(*) FROM titulos_fts f
                        JOIN titulos t ON t.id = f.id
                        WHERE titulos_fts MATCH ?
                        {where_extra}
                        AND t.poster IS NOT NULL
                    """
                    total = conn.execute(sql_count, [fts_q] + params_extra).fetchone()[0]
                except Exception:
                    resultados = []

            # Estrategia 2: LIKE sobre título si FTS da < 3 resultados
            if len(resultados) < 3:
                q_norm = _normalizar(q)
                tokens = q_norm.split()
                like_clauses = " OR ".join(
                    f"LOWER(t.titulo) LIKE ? OR LOWER(COALESCE(t.titulo_original,'')) LIKE ?"
                    for _ in tokens
                )
                like_params: list[Any] = []
                for tok in tokens:
                    like_params += [f"%{tok}%", f"%{tok}%"]

                sql_like = f"""
                    SELECT
                        t.id, t.tipo, t.titulo, t.titulo_original,
                        t.anio, t.poster, t.nota, t.generos, t.sinopsis, t.backdrop,
                        0 AS rank
                    FROM titulos t
                    WHERE ({like_clauses})
                    {where_extra}
                    AND t.poster IS NOT NULL
                    ORDER BY t.nota DESC NULLS LAST, t.anio DESC NULLS LAST
                    LIMIT ? OFFSET ?
                """
                like_rows = conn.execute(sql_like, like_params + params_extra + [limite, offset]).fetchall()
                # Merge sin duplicar
                ids_ya = {r["id"] for r in resultados}
                for r in like_rows:
                    if r["id"] not in ids_ya:
                        resultados.append(dict(r))
                        ids_ya.add(r["id"])

                total = max(total, len(resultados))

        else:
            # Sin query: devolver populares según filtros
            sql_pop = f"""
                SELECT id, tipo, titulo, titulo_original, anio, poster, nota, generos, sinopsis, backdrop,
                       0 AS rank
                FROM titulos t
                WHERE poster IS NOT NULL
                {where_extra}
                ORDER BY nota DESC NULLS LAST, id DESC
                LIMIT ? OFFSET ?
            """
            rows = conn.execute(sql_pop, params_extra + [limite, offset]).fetchall()
            resultados = [dict(r) for r in rows]
            total_row = conn.execute(
                f"SELECT COUNT(*) FROM titulos t WHERE poster IS NOT NULL {where_extra}",
                params_extra,
            ).fetchone()
            total = total_row[0] if total_row else 0

    finally:
        conn.close()

    return {"total": total, "resultados": resultados, "query": q}


def _sugerencias_busqueda(query: str, limite: int = 8) -> list[dict[str, Any]]:
    """Sugerencias rápidas para el autocomplete (solo título, poster, tipo, año)."""
    import unicodedata, re as _re

    def _fts_escape(q: str) -> str:
        tokens = _re.sub(r'[^\w\s]', ' ', q).split()
        return " ".join(f"{t}*" for t in tokens if len(t) >= 2)

    cfg = obtener_configuracion()
    conn = conectar(cfg.db_path)
    try:
        q = query.strip()
        if not q:
            return []
        fts_q = _fts_escape(q)
        if not fts_q:
            return []
        rows = conn.execute(
            """
            SELECT t.id, t.tipo, t.titulo, t.anio, t.poster, t.nota, t.generos
            FROM titulos_fts f
            JOIN titulos t ON t.id = f.id
            WHERE titulos_fts MATCH ?
            AND t.poster IS NOT NULL
            ORDER BY rank
            LIMIT ?
            """,
            [fts_q, limite],
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        # Fallback LIKE
        rows = conn.execute(
            """
            SELECT id, tipo, titulo, anio, poster, nota, generos
            FROM titulos
            WHERE titulo LIKE ? AND poster IS NOT NULL
            ORDER BY nota DESC NULLS LAST LIMIT ?
            """,
            [f"%{q}%", limite],
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _populares_home() -> dict[str, list[dict[str, Any]]]:
    """Devuelve populares y recientes para mostrar cuando el buscador está vacío."""
    cfg = obtener_configuracion()
    conn = conectar(cfg.db_path)
    try:
        def q(sql: str) -> list[dict[str, Any]]:
            return [dict(r) for r in conn.execute(sql).fetchall()]

        return {
            "peliculas": q("""
                SELECT id, tipo, titulo, anio, poster, nota, generos
                FROM titulos WHERE tipo='pelicula' AND poster IS NOT NULL AND nota IS NOT NULL
                ORDER BY nota DESC LIMIT 6
            """),
            "series": q("""
                SELECT id, tipo, titulo, anio, poster, nota, generos
                FROM titulos WHERE tipo='serie' AND poster IS NOT NULL AND nota IS NOT NULL
                ORDER BY nota DESC LIMIT 6
            """),
            "recientes": q("""
                SELECT id, tipo, titulo, anio, poster, nota, generos
                FROM titulos WHERE poster IS NOT NULL AND anio >= 2024
                ORDER BY id DESC LIMIT 6
            """),
        }
    finally:
        conn.close()


def _obtener_destacados_2026() -> list[dict[str, Any]]:
    """Devuelve hasta 10 títulos destacados con backdrop HD, logo PNG y sinopsis.
    Lee de la tabla hero_destacados (orden manual) y si el título no está en la DB
    lo importa de TMDB automáticamente."""
    global _HERO_CACHE
    ahora = time.monotonic()
    with _CACHE_LOCK:
        if _HERO_CACHE and (ahora - _HERO_CACHE[0]) < _CACHE_TTL_SEG:
            return _HERO_CACHE[1]

    cfg = _config_interactiva()
    conn = conectar(cfg.db_path)
    migrar(conn)
    try:
        # 1) Leer la lista curada de hero_destacados
        hero_rows = conn.execute(
            "SELECT posicion, tmdb_id, tipo FROM hero_destacados ORDER BY posicion"
        ).fetchall()

        # 2) Si no hay tabla/filas, fallback al comportamiento anterior
        if not hero_rows:
            filas = conn.execute(
                """
                SELECT id, tipo, titulo, sinopsis, anio, poster, tmdb_id, url
                FROM titulos
                WHERE tmdb_id IS NOT NULL AND poster IS NOT NULL
                ORDER BY (sinopsis IS NOT NULL) DESC, anio DESC, id ASC
                LIMIT 40
                """
            ).fetchall()
            candidatas = [dict(f) for f in filas]
        else:
            candidatas = []
            for _pos, tmdb_id, tipo in hero_rows:
                # Buscar en DB por tmdb_id
                fila = conn.execute(
                    "SELECT id, tipo, titulo, sinopsis, anio, poster, tmdb_id, url FROM titulos WHERE tmdb_id=? LIMIT 1",
                    (tmdb_id,)
                ).fetchone()
                if fila:
                    candidatas.append(dict(fila))
                else:
                    # Importar desde TMDB y agregar a DB
                    try:
                        meta = _admin_tmdb_import(tmdb_id, tipo)
                        if meta:
                            new_id = _admin_add_titulo(meta)
                            fila2 = conn.execute(
                                "SELECT id, tipo, titulo, sinopsis, anio, poster, tmdb_id, url FROM titulos WHERE id=? LIMIT 1",
                                (new_id,)
                            ).fetchone()
                            if fila2:
                                candidatas.append(dict(fila2))
                    except Exception as exc:
                        logger.warning("Hero: no se pudo importar tmdb_id=%s: %s", tmdb_id, exc)
    finally:
        conn.close()

    resultado: list[dict[str, Any]] = []
    for item in candidatas:
        if len(resultado) >= 10:
            break
        tmdb_id = item.get("tmdb_id")
        tipo = item.get("tipo", "pelicula")
        if not tmdb_id:
            continue
        extras = _obtener_extras_tmdb(int(tmdb_id), tipo)
        backdrop = extras.get("backdrop")
        logo = extras.get("logo_png") or _obtener_logo_tmdb(int(tmdb_id), tipo)
        if not backdrop:
            continue
        item["backdrop"] = backdrop
        item["logo_png"] = logo
        item["trailer_yt"] = extras.get("trailer_yt")
        resultado.append(item)

    with _CACHE_LOCK:
        _HERO_CACHE = (ahora, resultado)
    return resultado


_SECCIONES_CACHE: tuple[float, list[dict[str, Any]]] | None = None


def _obtener_secciones_home() -> list[dict[str, Any]]:
    """Genera secciones temáticas del home con títulos reales del catálogo."""
    global _SECCIONES_CACHE
    ahora = time.monotonic()
    with _CACHE_LOCK:
        if _SECCIONES_CACHE and (ahora - _SECCIONES_CACHE[0]) < _CACHE_TTL_SEG:
            return _SECCIONES_CACHE[1]

    cfg = obtener_configuracion()
    conn = conectar(cfg.db_path)
    migrar(conn)

    def _query(where: str, order: str, limit: int = 20) -> list[dict[str, Any]]:
        sql = f"""
            SELECT id, tipo, titulo, anio, poster, nota, generos, sinopsis, backdrop, tmdb_id
            FROM titulos
            WHERE poster IS NOT NULL AND {where}
            ORDER BY {order}
            LIMIT {limit}
        """
        return [dict(r) for r in conn.execute(sql).fetchall()]

    secciones: list[dict[str, Any]] = []

    # 1. Recomendadas — mejor nota con poster
    secciones.append({"id": "recomendadas", "titulo": "🎬 Películas Recomendadas", "items": _query(
        "tipo='pelicula' AND nota IS NOT NULL AND nota > 0", "nota DESC, id DESC", 20)})

    # 2. Clásicos infalibles — antes de 2000
    secciones.append({"id": "clasicos", "titulo": "🏆 Clásicos Infalibles", "items": _query(
        "tipo='pelicula' AND anio IS NOT NULL AND anio <= 2000 AND anio >= 1960",
        "nota DESC, anio DESC", 20)})

    # 3. Acción sin límites
    secciones.append({"id": "accion", "titulo": "💥 Acción Sin Límites", "items": _query(
        "tipo='pelicula' AND (generos LIKE '%Accion%' OR generos LIKE '%Action%' OR generos LIKE '%Acción%')",
        "nota DESC, id DESC", 20)})

    # 4. Miedo, pero miedo
    secciones.append({"id": "terror", "titulo": "😱 Miedo, Pero Miedo", "items": _query(
        "tipo='pelicula' AND (generos LIKE '%Terror%' OR generos LIKE '%Horror%')",
        "nota DESC, id DESC", 20)})

    # 5. Magia en tu pantalla — Harry Potter + Animales Fantásticos
    hp_items = _query(
        "(titulo LIKE '%Harry Potter%' OR titulo LIKE '%Animales Fant%' OR titulo LIKE '%Grindelwald%' OR titulo LIKE '%Dumbledore%') AND tipo='pelicula'",
        "anio ASC", 20)
    if hp_items:
        secciones.append({"id": "magia", "titulo": "🧙 Magia en Tu Pantalla", "items": hp_items})

    # 6. Animación con emoción
    secciones.append({"id": "animacion", "titulo": "✨ Animación con Emoción", "items": _query(
        "tipo='pelicula' AND (generos LIKE '%Animaci%' OR generos LIKE '%Animación%' OR generos LIKE '%Animation%')",
        "nota DESC, id DESC", 20)})

    # 7. Ciencia Ficción
    secciones.append({"id": "scifi", "titulo": "🚀 Mundos de Ciencia Ficción", "items": _query(
        "tipo='pelicula' AND (generos LIKE '%Ciencia%' OR generos LIKE '%Sci-Fi%' OR generos LIKE '%ciencia%')",
        "nota DESC, id DESC", 20)})

    # 8. Risas aseguradas
    secciones.append({"id": "comedia", "titulo": "😂 Risas Aseguradas", "items": _query(
        "tipo='pelicula' AND generos LIKE '%Comedia%'",
        "nota DESC, id DESC", 20)})

    # 9. Romance que enamora
    secciones.append({"id": "romance", "titulo": "💕 Romance que Enamora", "items": _query(
        "tipo='pelicula' AND generos LIKE '%Romance%'",
        "nota DESC, id DESC", 20)})

    # 10. Series que te atrapan
    secciones.append({"id": "series", "titulo": "📺 Series que Te Atrapan", "items": _query(
        "tipo='serie' AND nota IS NOT NULL AND nota > 0",
        "nota DESC, id DESC", 20)})

    # 11. Estrenos y recién agregadas
    secciones.append({"id": "estrenos", "titulo": "🆕 Estrenos y Recién Agregadas", "items": _query(
        "anio >= 2024", "id DESC", 20)})

    # Filtrar secciones vacías
    secciones = [s for s in secciones if s["items"]]

    conn.close()
    with _CACHE_LOCK:
        _SECCIONES_CACHE = (ahora, secciones)
    return secciones


def _listar_titulos_con_conteo() -> list[dict[str, Any]]:
    """Consulta todos los títulos en SQLite junto con conteo de fuentes e idiomas."""
    cfg = obtener_configuracion()
    conn = conectar(cfg.db_path)
    migrar(conn)
    try:
        filas = conn.execute(
            """
            SELECT
                t.*,
                COUNT(f.id) AS fuentes_count,
                GROUP_CONCAT(DISTINCT f.audio) AS idiomas
            FROM titulos t
            LEFT JOIN fuentes f ON f.titulo_id = t.id
            GROUP BY t.id
            ORDER BY fuentes_count DESC, t.id ASC
            """
        ).fetchall()
        return [dict(fila) for fila in filas]
    finally:
        conn.close()


def _reescribir_dominio(url: str, base_url: str) -> str:
    """Reemplaza el dominio guardado en BD por el dominio activo en CUEVANA_BASE."""
    parsed_url = urlparse(url)
    parsed_base = urlparse(base_url)
    if not parsed_base.scheme or not parsed_base.netloc:
        return url
    ruta = parsed_url.path or "/"
    query = f"?{parsed_url.query}" if parsed_url.query else ""
    return f"{parsed_base.scheme}://{parsed_base.netloc}{ruta}{query}"


def _obtener_o_completar_ficha(titulo_id: int) -> dict[str, Any] | None:
    """Devuelve la ficha y sus fuentes o episodios; si faltan, los extrae al vuelo."""
    cfg = _config_interactiva()
    conn = conectar(cfg.db_path)
    migrar(conn)
    try:
        fila = conn.execute("SELECT * FROM titulos WHERE id = ?", (titulo_id,)).fetchone()
        if fila is None:
            return None
        datos = dict(fila)

        if datos.get("tipo") == "pelicula":
            fuentes = [
                dict(f)
                for f in conn.execute(
                    "SELECT audio, servidor, embed, proxy "
                    "FROM fuentes WHERE titulo_id = ? ORDER BY id",
                    (titulo_id,),
                ).fetchall()
            ]
            if not fuentes:
                try:
                    url_fetch = _reescribir_dominio(str(datos["url"]), cfg.base_url)
                    with ClienteHTTP(cfg) as cliente:
                        html = cliente.obtener_html(url_fetch)
                    pelicula = parsear_ficha_pelicula(html, str(datos["url"]))
                    upsert_titulo_completo(conn, pelicula)

                    fila_act = conn.execute(
                        "SELECT * FROM titulos WHERE id = ?", (titulo_id,)
                    ).fetchone()
                    if fila_act is not None:
                        datos = dict(fila_act)
                    fuentes = [
                        dict(f)
                        for f in conn.execute(
                            "SELECT audio, servidor, embed, proxy "
                            "FROM fuentes WHERE titulo_id = ? ORDER BY id",
                            (titulo_id,),
                        ).fetchall()
                    ]
                except Exception as exc:
                    logger.exception(
                        "No se pudo extraer película bajo demanda (%s): %s", datos["url"], exc
                    )
            for f in fuentes:
                if not f.get("embed") and f.get("proxy"):
                    embed_limpio, _ = decodificar_proxy(str(f["proxy"]))
                    if embed_limpio:
                        f["embed"] = embed_limpio

            datos["fuentes"] = fuentes
            datos["episodios"] = []
            datos["similares"] = _obtener_similares(conn, datos)
            likes, comentarios = _obtener_interacciones(conn, titulo_id)
            datos["likes"] = likes
            datos["comentarios"] = comentarios
            datos["viendo"] = _registrar_viendo(titulo_id, "")
            if datos.get("tmdb_id"):
                extras = _obtener_extras_tmdb(int(datos["tmdb_id"]), "pelicula")
                datos.update(extras)
            else:
                datos["backdrop"] = None
                datos["trailer_yt"] = None
                datos["actores"] = []
                datos["logo_png"] = None
            return datos

        episodios = [
            dict(e)
            for e in conn.execute(
                "SELECT id, temporada, episodio, titulo, url "
                "FROM episodios WHERE serie_id = ? ORDER BY temporada ASC, episodio ASC",
                (titulo_id,),
            ).fetchall()
        ]
        if not episodios:
            try:
                url_fetch = _reescribir_dominio(str(datos["url"]), cfg.base_url)
                with ClienteHTTP(cfg) as cliente:
                    html_serie = cliente.obtener_html(url_fetch)
                    serie = parsear_ficha_serie(html_serie, str(datos["url"]))
                    upsert_titulo_completo(conn, serie)
                    for temp_url in serie.temporadas_urls:
                        temp_fetch = _reescribir_dominio(temp_url, cfg.base_url)
                        html_temp = cliente.obtener_html(temp_fetch)
                        for ep in parsear_temporada(html_temp, temp_url):
                            upsert_episodio(conn, titulo_id, ep)

                fila_act = conn.execute(
                    "SELECT * FROM titulos WHERE id = ?", (titulo_id,)
                ).fetchone()
                if fila_act is not None:
                    datos = dict(fila_act)
                episodios = [
                    dict(e)
                    for e in conn.execute(
                        "SELECT id, temporada, episodio, titulo, url "
                        "FROM episodios WHERE serie_id = ? ORDER BY temporada ASC, episodio ASC",
                        (titulo_id,),
                    ).fetchall()
                ]
            except Exception as exc:
                logger.exception(
                    "No se pudo extraer serie bajo demanda (%s): %s", datos["url"], exc
                )

        datos["fuentes"] = []
        datos["episodios"] = episodios
        datos["similares"] = _obtener_similares(conn, datos)
        likes, comentarios = _obtener_interacciones(conn, titulo_id)
        datos["likes"] = likes
        datos["comentarios"] = comentarios
        datos["viendo"] = _registrar_viendo(titulo_id, "")
        if datos.get("tmdb_id"):
            datos.update(_obtener_extras_tmdb(int(datos["tmdb_id"]), "serie"))
        else:
            datos["backdrop"] = None
            datos["trailer_yt"] = None
            datos["actores"] = []
            datos["logo_png"] = None
        return datos
    finally:
        conn.close()


def _obtener_fuentes_episodio(url_episodio: str) -> dict[str, Any]:
    """Extrae al vuelo las fuentes de reproducción de un episodio concreto."""
    cfg = _config_interactiva()
    url_fetch = _reescribir_dominio(url_episodio, cfg.base_url)
    with ClienteHTTP(cfg) as cliente:
        html = cliente.obtener_html(url_fetch)
    ep = parsear_ficha_episodio(html, url_episodio)
    return {
        "temporada": ep.temporada,
        "episodio": ep.episodio,
        "titulo": ep.titulo,
        "tmdb_id": ep.tmdb_id,
        "fuentes": [
            {
                "audio": f.audio,
                "servidor": f.servidor,
                "embed": f.embed,
                "proxy": f.proxy,
            }
            for f in ep.fuentes
        ],
    }


_PLAYLIST_CACHE: dict[str, tuple[float, str]] = {}  # url_m3u8 → (ts, contenido_reescrito)


def _prewarm_fuentes(fuentes: list[dict[str, Any]]) -> None:
    """Precalienta _STREAM_CACHE y _PLAYLIST_CACHE resolviendo embed→m3u8→playlist."""
    def _prewarm_una(embed_url: str) -> None:
        # 1. resolver embed → m3u8
        with _CACHE_LOCK:
            ya = embed_url in _STREAM_CACHE and (
                time.monotonic() - _STREAM_CACHE[embed_url][0] < _CACHE_TTL_SEG
            )
        if ya:
            m3u8_url = _STREAM_CACHE[embed_url][1]
        else:
            try:
                m3u8_url = _resolver_m3u8(embed_url)
            except Exception:
                return
        if not m3u8_url:
            return

        # 2. bajar y cachear el master playlist ya reescrito
        with _CACHE_LOCK:
            ya_pl = m3u8_url in _PLAYLIST_CACHE and (
                time.monotonic() - _PLAYLIST_CACHE[m3u8_url][0] < _CACHE_TTL_SEG
            )
        if ya_pl:
            return
        try:
            parsed = urlparse(embed_url)
            referer = f"{parsed.scheme}://{parsed.netloc}/"
            resp = _sesion_hls().get(
                m3u8_url,
                headers={"Referer": referer},
                impersonate="chrome",
                timeout=10,
            )
            if resp.status_code < 400:
                reescrito = _reescribir_m3u8(resp.text, m3u8_url, referer)
                with _CACHE_LOCK:
                    _PLAYLIST_CACHE[m3u8_url] = (time.monotonic(), reescrito)
        except Exception:
            pass

    for f in fuentes[:4]:
        url = f.get("embed") or f.get("proxy")
        if url and url.startswith(("http://", "https://")):
            t = threading.Thread(target=_prewarm_una, args=(url,), daemon=True)
            t.start()


# ── Funciones API Admin ──────────────────────────────────────────────────

def _admin_dashboard_stats() -> dict[str, Any]:
    cfg = obtener_configuracion()
    conn = conectar(cfg.db_path)
    migrar(conn)
    try:
        def q(sql: str) -> int:
            return conn.execute(sql).fetchone()[0]
        return {
            "total_peliculas": q("SELECT COUNT(*) FROM titulos WHERE tipo='pelicula'"),
            "total_series":    q("SELECT COUNT(*) FROM titulos WHERE tipo='serie'"),
            "total_episodios": q("SELECT COUNT(*) FROM episodios"),
            "total_fuentes":   q("SELECT COUNT(*) FROM fuentes"),
            "sin_poster":      q("SELECT COUNT(*) FROM titulos WHERE poster IS NULL"),
            "sin_tmdb":        q("SELECT COUNT(*) FROM titulos WHERE tmdb_id IS NULL"),
            "sin_sinopsis":    q("SELECT COUNT(*) FROM titulos WHERE sinopsis IS NULL"),
            "sin_fuentes":     q("SELECT COUNT(*) FROM titulos t LEFT JOIN fuentes f ON f.titulo_id=t.id WHERE f.id IS NULL"),
            "duplicados":      q("SELECT COUNT(*) FROM (SELECT titulo,anio,COUNT(*) c FROM titulos GROUP BY titulo,anio HAVING c>1)"),
            "con_nota":        q("SELECT COUNT(*) FROM titulos WHERE nota IS NOT NULL AND nota > 0"),
        }
    finally:
        conn.close()


def _admin_listar_titulos(tipo: str = "", busqueda: str = "", offset: int = 0, limite: int = 50) -> dict[str, Any]:
    cfg = obtener_configuracion()
    conn = conectar(cfg.db_path)
    migrar(conn)
    try:
        where = []
        params: list[Any] = []
        if tipo:
            where.append("tipo = ?"); params.append(tipo)
        if busqueda:
            where.append("(titulo LIKE ? OR CAST(id AS TEXT) = ?)")
            params += [f"%{busqueda}%", busqueda]
        w = ("WHERE " + " AND ".join(where)) if where else ""
        total = conn.execute(f"SELECT COUNT(*) FROM titulos {w}", params).fetchone()[0]
        rows = conn.execute(
            f"SELECT id,tipo,titulo,anio,poster,nota,generos,tmdb_id,sinopsis,duracion,backdrop FROM titulos {w} ORDER BY id DESC LIMIT ? OFFSET ?",
            params + [limite, offset]
        ).fetchall()
        return {"total": total, "items": [dict(r) for r in rows]}
    finally:
        conn.close()


def _admin_get_titulo(titulo_id: int) -> dict[str, Any] | None:
    cfg = obtener_configuracion()
    conn = conectar(cfg.db_path)
    migrar(conn)
    try:
        row = conn.execute("SELECT * FROM titulos WHERE id = ?", (titulo_id,)).fetchone()
        if not row:
            return None
        data = dict(row)
        data["fuentes"] = [dict(f) for f in conn.execute(
            "SELECT * FROM fuentes WHERE titulo_id = ? ORDER BY id", (titulo_id,)).fetchall()]
        data["episodios"] = [dict(e) for e in conn.execute(
            "SELECT * FROM episodios WHERE serie_id = ? ORDER BY temporada,episodio", (titulo_id,)).fetchall()]
        return data
    finally:
        conn.close()


def _admin_update_titulo(titulo_id: int, campos: dict[str, Any]) -> bool:
    permitidos = {"titulo","titulo_original","sinopsis","anio","duracion","nota","poster","backdrop","tmdb_id","generos","tipo","slug"}
    updates = {k: v for k, v in campos.items() if k in permitidos}
    if not updates:
        return False
    cfg = obtener_configuracion()
    conn = conectar(cfg.db_path)
    migrar(conn)
    try:
        # Registrar en log de cambios
        from datetime import UTC, datetime
        ahora = datetime.now(UTC).isoformat(timespec="seconds")
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        set_clause += ", actualizado_en = ?"
        with conn:
            conn.execute(
                f"UPDATE titulos SET {set_clause} WHERE id = ?",
                list(updates.values()) + [ahora, titulo_id]
            )
            # Actualizar FTS
            conn.execute("DELETE FROM titulos_fts WHERE id = ?", (titulo_id,))
            row = conn.execute("SELECT titulo,titulo_original,sinopsis,generos,anio,tipo,id FROM titulos WHERE id=?", (titulo_id,)).fetchone()
            if row:
                conn.execute("INSERT INTO titulos_fts(titulo,titulo_original,sinopsis,generos,anio,tipo,id) VALUES(?,?,?,?,?,?,?)",
                    [row[0] or "", row[1] or "", row[2] or "", row[3] or "", str(row[4] or ""), row[5], row[6]])
        return True
    finally:
        conn.close()


def _admin_delete_titulo(titulo_id: int) -> bool:
    cfg = obtener_configuracion()
    conn = conectar(cfg.db_path)
    migrar(conn)
    try:
        with conn:
            conn.execute("DELETE FROM fuentes WHERE titulo_id = ?", (titulo_id,))
            conn.execute("DELETE FROM episodios WHERE serie_id = ?", (titulo_id,))
            conn.execute("DELETE FROM interacciones WHERE titulo_id = ?", (titulo_id,))
            conn.execute("DELETE FROM comentarios WHERE titulo_id = ?", (titulo_id,))
            conn.execute("DELETE FROM titulos_fts WHERE id = ?", (titulo_id,))
            conn.execute("DELETE FROM titulos WHERE id = ?", (titulo_id,))
        return True
    finally:
        conn.close()


def _admin_tmdb_import(tmdb_id: int, tipo: str = "pelicula") -> dict[str, Any] | None:
    """Importa metadatos de un título desde la API de TMDB."""
    ruta = "tv" if tipo == "serie" else "movie"
    try:
        resp = _sesion_hls().get(
            f"{_TMDB_API_BASE}/{ruta}/{tmdb_id}?language=es-MX&append_to_response=credits,videos",
            headers=_TMDB_API_HDRS, timeout=12
        )
        if resp.status_code != 200:
            return None
        d = resp.json()
        generos = ", ".join(g["name"] for g in d.get("genres", []))
        cast = d.get("credits", {}).get("cast", [])[:8]
        actores = [{"nombre": a.get("name",""), "personaje": a.get("character",""),
                    "foto": f"https://image.tmdb.org/t/p/w185{a['profile_path']}" if a.get("profile_path") else None}
                   for a in cast]
        videos = d.get("videos", {}).get("results", [])
        trailer = next((v["key"] for v in videos if v.get("type") == "Trailer" and v.get("site") == "YouTube"), None)
        fecha = d.get("release_date") or d.get("first_air_date") or ""
        anio = int(fecha[:4]) if fecha and fecha[:4].isdigit() else None
        mins = d.get("runtime") or (d.get("episode_run_time") or [None])[0]
        return {
            "tmdb_id": tmdb_id,
            "tipo": tipo,
            "titulo": d.get("title") or d.get("name") or "",
            "titulo_original": d.get("original_title") or d.get("original_name") or "",
            "sinopsis": d.get("overview") or "",
            "anio": anio,
            "duracion": f"{mins} min" if mins else None,
            "nota": d.get("vote_average") or None,
            "generos": generos,
            "poster": f"https://image.tmdb.org/t/p/w500{d['poster_path']}" if d.get("poster_path") else None,
            "backdrop": f"https://image.tmdb.org/t/p/original{d['backdrop_path']}" if d.get("backdrop_path") else None,
            "trailer_yt": trailer,
            "actores": actores,
        }
    except Exception as exc:
        logger.warning("Error importando TMDB %s: %s", tmdb_id, exc)
        return None


def _admin_diagnostico(limite: int = 100) -> list[dict[str, Any]]:
    """Detecta problemas de asociación en el catálogo."""
    cfg = obtener_configuracion()
    conn = conectar(cfg.db_path)
    migrar(conn)
    try:
        problemas = []
        # Películas con fuentes pero sin tmdb_id
        rows = conn.execute("""
            SELECT t.id, t.titulo, t.anio, t.tipo, t.poster, t.tmdb_id,
                   COUNT(f.id) as n_fuentes
            FROM titulos t
            LEFT JOIN fuentes f ON f.titulo_id = t.id
            WHERE t.tmdb_id IS NULL AND t.poster IS NOT NULL
            GROUP BY t.id HAVING n_fuentes > 0
            ORDER BY t.id DESC LIMIT ?
        """, (limite,)).fetchall()
        for r in rows:
            problemas.append({**dict(r), "problema": "sin_tmdb_con_fuentes"})

        # Duplicados por título
        dups = conn.execute("""
            SELECT titulo, anio, COUNT(*) c, GROUP_CONCAT(id) ids, tipo
            FROM titulos GROUP BY titulo, anio, tipo HAVING c > 1
            ORDER BY c DESC LIMIT 50
        """).fetchall()
        for r in dups:
            problemas.append({
                "titulo": r["titulo"], "anio": r["anio"], "tipo": r["tipo"],
                "ids": r["ids"], "problema": "duplicado", "c": r["c"]
            })

        return problemas
    finally:
        conn.close()


def _admin_add_titulo(datos: dict[str, Any]) -> int:
    """Crea un nuevo título en el catálogo."""
    from datetime import UTC, datetime
    cfg = obtener_configuracion()
    conn = conectar(cfg.db_path)
    migrar(conn)
    try:
        ahora = datetime.now(UTC).isoformat(timespec="seconds")
        titulo = datos.get("titulo", "").strip()
        tipo = datos.get("tipo", "pelicula")
        slug = re.sub(r"[^\w\-]", "-", titulo.lower())[:60]
        with conn:
            cur = conn.execute("""
                INSERT INTO titulos (slug,tipo,url,titulo,titulo_original,sinopsis,anio,duracion,nota,poster,backdrop,tmdb_id,generos,actualizado_en)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (slug, tipo, f"https://pelibox.local/{tipo}/{slug}",
                  titulo, datos.get("titulo_original",""), datos.get("sinopsis",""),
                  datos.get("anio"), datos.get("duracion"), datos.get("nota"),
                  datos.get("poster"), datos.get("backdrop"), datos.get("tmdb_id"),
                  datos.get("generos",""), ahora))
            new_id = cur.lastrowid
            # Agregar a FTS
            conn.execute("INSERT INTO titulos_fts(titulo,titulo_original,sinopsis,generos,anio,tipo,id) VALUES(?,?,?,?,?,?,?)",
                [titulo, datos.get("titulo_original",""), datos.get("sinopsis",""),
                 datos.get("generos",""), str(datos.get("anio") or ""), tipo, new_id])
        return new_id
    finally:
        conn.close()


class ManejadorAppCine(BaseHTTPRequestHandler):
    """Manejador HTTP para la interfaz web, API y proxy HLS sin publicidad."""

    def log_message(self, format: str, *args: object) -> None:
        """Redirige logs HTTP al logger de archivo para mantener limpia la consola."""
        logger.info("%s - %s", self.address_string(), format % args)

    def _enviar_json(self, payload: object, estado: HTTPStatus = HTTPStatus.OK) -> None:
        cuerpo = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(estado)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.end_headers()
        self.wfile.write(cuerpo)

    def do_GET(self) -> None:  # noqa: N802
        """Atiende la interfaz web, APIs de catálogo/fichas y el proxy HLS."""
        analizada = urlparse(self.path)

        # ── Admin panel ──────────────────────────────────────────────
        if analizada.path == "/admin" or analizada.path == "/admin/":
            if ADMIN_HTML.exists():
                contenido = ADMIN_HTML.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(contenido)))
                self.end_headers()
                self.wfile.write(contenido)
            else:
                self._enviar_json({"error": "admin.html no encontrado"}, HTTPStatus.NOT_FOUND)
            return

        if analizada.path.startswith("/admin/api/"):
            token = _admin_get_token(self)
            if not _admin_session_valid(token):
                self._enviar_json({"error": "No autorizado"}, HTTPStatus.UNAUTHORIZED)
                return
            ruta_admin = analizada.path[len("/admin/api"):]
            qs = parse_qs(analizada.query)

            if ruta_admin == "/stats":
                self._enviar_json(_admin_dashboard_stats())
                return

            if ruta_admin == "/titulos":
                res = _admin_listar_titulos(
                    tipo=qs.get("tipo", [""])[0],
                    busqueda=qs.get("q", [""])[0],
                    offset=int(qs.get("offset", ["0"])[0]),
                    limite=int(qs.get("limite", ["50"])[0]),
                )
                self._enviar_json(res)
                return

            if ruta_admin.startswith("/titulo/") and ruta_admin.count("/") == 2:
                tid = ruta_admin.split("/")[-1]
                if tid.isdigit():
                    ficha = _admin_get_titulo(int(tid))
                    if ficha:
                        self._enviar_json(ficha)
                    else:
                        self._enviar_json({"error": "No encontrado"}, HTTPStatus.NOT_FOUND)
                else:
                    self._enviar_json({"error": "ID inválido"}, HTTPStatus.BAD_REQUEST)
                return

            if ruta_admin == "/diagnostico":
                self._enviar_json(_admin_diagnostico())
                return

            if ruta_admin == "/tmdb":
                tmdb_id = qs.get("id", [""])[0]
                tipo_t  = qs.get("tipo", ["pelicula"])[0]
                if not tmdb_id.isdigit():
                    self._enviar_json({"error": "ID TMDB inválido"}, HTTPStatus.BAD_REQUEST)
                    return
                data = _admin_tmdb_import(int(tmdb_id), tipo_t)
                if data:
                    self._enviar_json(data)
                else:
                    self._enviar_json({"error": "No se pudo importar de TMDB"}, HTTPStatus.BAD_GATEWAY)
                return

            if ruta_admin == "/sync/estado":
                self._enviar_json(estado_sync())
                return

            if ruta_admin == "/sync/forzar":
                ejecutar_sync_ahora()
                self._enviar_json({"ok": True, "msg": "Sync forzado — el ciclo arrancará en segundos"})
                return

            if ruta_admin == "/hero/list":
                cfg2 = _config_interactiva()
                conn2 = conectar(cfg2.db_path)
                try:
                    rows = conn2.execute(
                        """SELECT h.posicion, h.tmdb_id, h.tipo,
                                  t.titulo, t.anio, t.poster
                           FROM hero_destacados h
                           LEFT JOIN titulos t ON t.tmdb_id = h.tmdb_id
                           ORDER BY h.posicion"""
                    ).fetchall()
                    self._enviar_json([dict(r) for r in rows])
                finally:
                    conn2.close()
                return

            if ruta_admin == "/hero/save":
                # datos: lista [{posicion, tmdb_id, tipo}]
                items = datos if isinstance(datos, list) else datos.get("items", [])
                cfg2 = _config_interactiva()
                conn2 = conectar(cfg2.db_path)
                try:
                    conn2.execute("DELETE FROM hero_destacados")
                    conn2.executemany(
                        "INSERT INTO hero_destacados (posicion,tmdb_id,tipo) VALUES (?,?,?)",
                        [(i.get("posicion", idx+1), i["tmdb_id"], i.get("tipo","pelicula"))
                         for idx, i in enumerate(items)]
                    )
                    conn2.commit()
                finally:
                    conn2.close()
                global _HERO_CACHE
                _HERO_CACHE = None
                self._enviar_json({"ok": True})
                return

            self._enviar_json({"error": "Ruta admin no encontrada"}, HTTPStatus.NOT_FOUND)
            return
        # ── Fin Admin panel ───────────────────────────────────────────

        if analizada.path in ("/", "/index.html"):
            contenido = INDEX_HTML.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(contenido)))
            self.end_headers()
            self.wfile.write(contenido)
            return

        if analizada.path in ("/tv", "/tv/"):
            tv_html = Path(__file__).parent / "web" / "tv.html"
            if tv_html.exists():
                contenido = tv_html.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(contenido)))
                self.end_headers()
                self.wfile.write(contenido)
            else:
                self.send_error(HTTPStatus.NOT_FOUND)
            return

        if analizada.path == "/logo.png" and LOGO_PNG.exists():
            contenido = LOGO_PNG.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(contenido)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(contenido)
            return

        if analizada.path in ("/manifest.json", "/sw.js"):
            nombre = analizada.path.lstrip("/")
            archivo = Path(__file__).parent / "web" / nombre
            if archivo.exists():
                contenido = archivo.read_bytes()
                ctype = "application/json" if nombre.endswith(".json") else "application/javascript"
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(contenido)))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(contenido)
                return

        if analizada.path == "/api/titulos":
            self._enviar_json(_listar_titulos_con_conteo())
            return

        if analizada.path == "/api/secciones":
            self._enviar_json(_obtener_secciones_home())
            return

        if analizada.path == "/api/buscar":
            qs = parse_qs(analizada.query)
            resultado = _buscar_catalogo(
                query=qs.get("q", [""])[0],
                tipo=qs.get("tipo", [""])[0],
                genero=qs.get("genero", [""])[0],
                anio=qs.get("anio", [""])[0],
                orden=qs.get("orden", ["relevancia"])[0],
                limite=int(qs.get("limite", ["40"])[0]),
                offset=int(qs.get("offset", ["0"])[0]),
            )
            self._enviar_json(resultado)
            return

        if analizada.path == "/api/sugerencias":
            qs = parse_qs(analizada.query)
            sugs = _sugerencias_busqueda(qs.get("q", [""])[0])
            self._enviar_json(sugs)
            return

        if analizada.path == "/api/populares":
            self._enviar_json(_populares_home())
            return

        if analizada.path == "/api/logos":
            # Devuelve {tmdb_id: logo_url} para todos los títulos con tmdb_id.
            # Resuelve en paralelo — si no está en cache dispara threads en background
            # y devuelve lo que ya esté disponible de forma inmediata.
            qs = parse_qs(analizada.query)
            tipo_filtro = qs.get("tipo", [""])[0].strip()  # "serie" | "pelicula" | ""
            cfg2 = obtener_configuracion()
            conn2 = conectar(cfg2.db_path)
            migrar(conn2)
            try:
                q = "SELECT id, tipo, tmdb_id FROM titulos WHERE tmdb_id IS NOT NULL"
                if tipo_filtro:
                    q += f" AND tipo = '{tipo_filtro}'"
                filas2 = conn2.execute(q).fetchall()
            finally:
                conn2.close()

            resultado_logos: dict[str, str | None] = {}
            pendientes: list[tuple[int, str]] = []
            for fila in filas2:
                tid = int(fila["tmdb_id"])
                tp = str(fila["tipo"])
                key = (tid, tp)
                with _CACHE_LOCK:
                    if key in _LOGO_CACHE:  # type: ignore[operator]
                        resultado_logos[str(fila["id"])] = _LOGO_CACHE[key]  # type: ignore[index]
                    else:
                        pendientes.append((tid, tp))

            # Lanzar threads para los que no están en cache (hasta 20 en paralelo)
            def _fetch_logo(tmdb_id: int, tipo: str) -> None:
                _obtener_logo_tmdb(tmdb_id, tipo)

            for tid, tp in pendientes[:20]:
                threading.Thread(target=_fetch_logo, args=(tid, tp), daemon=True).start()

            self._enviar_json(resultado_logos)
            return

        if analizada.path == "/api/destacados_2026":
            self._enviar_json(_obtener_destacados_2026())
            return

        if analizada.path == "/api/ficha":
            qs = parse_qs(analizada.query)
            raw_id = qs.get("id", [""])[0]
            if not raw_id.isdigit():
                self._enviar_json({"error": "ID inválido"}, HTTPStatus.BAD_REQUEST)
                return
            ficha = _obtener_o_completar_ficha(int(raw_id))
            if ficha is None:
                self._enviar_json({"error": "Título no encontrado"}, HTTPStatus.NOT_FOUND)
                return
            self._enviar_json(ficha)
            # Pre-warm el _STREAM_CACHE con las fuentes de la ficha en background
            if ficha.get("tipo") == "pelicula":
                _prewarm_fuentes(ficha.get("fuentes") or [])
            return

        if analizada.path == "/api/episodio":
            qs = parse_qs(analizada.query)
            url_ep = qs.get("url", [""])[0].strip()
            if not url_ep.startswith(("http://", "https://")):
                self._enviar_json({"error": "URL de episodio inválida"}, HTTPStatus.BAD_REQUEST)
                return
            try:
                self._enviar_json(_obtener_fuentes_episodio(url_ep))
            except Exception as exc:
                logger.exception("Error extrayendo episodio %s: %s", url_ep, exc)
                self._enviar_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if analizada.path == "/api/resolver_stream":
            qs = parse_qs(analizada.query)
            embed_url = qs.get("url", [""])[0].strip()
            if not embed_url.startswith(("http://", "https://")):
                self._enviar_json({"hls_url": None})
                return
            try:
                m3u8 = _resolver_m3u8(embed_url)
                if m3u8:
                    parsed = urlparse(embed_url)
                    ref = f"{parsed.scheme}://{parsed.netloc}/"
                    hls_local = (
                        f"/api/hls?url={quote(m3u8, safe='')}&ref={quote(ref, safe='')}"
                    )
                    self._enviar_json({"hls_url": hls_local})
                else:
                    self._enviar_json({"hls_url": None})
            except Exception as exc:
                logger.warning("No se pudo resolver stream directo de %s: %s", embed_url, exc)
                self._enviar_json({"hls_url": None})
            return

        if analizada.path == "/api/hls":
            qs = parse_qs(analizada.query)
            target_url = qs.get("url", [""])[0].strip()
            referer = qs.get("ref", [""])[0].strip()
            if not target_url.startswith(("http://", "https://")):
                self.send_error(HTTPStatus.BAD_REQUEST, "URL inválida")
                return
            try:
                cabeceras = {"Referer": referer} if referer else {}
                es_playlist = ".m3u8" in target_url
                if es_playlist:
                    # Servir desde cache si está disponible → 0ms de red
                    ahora = time.monotonic()
                    with _CACHE_LOCK:
                        cacheado_pl = _PLAYLIST_CACHE.get(target_url)
                    if cacheado_pl and (ahora - cacheado_pl[0]) < _CACHE_TTL_SEG:
                        texto = cacheado_pl[1]
                    else:
                        resp = _sesion_hls().get(
                            target_url,
                            headers=cabeceras,
                            impersonate="chrome",
                            timeout=15,
                        )
                        if resp.status_code >= 400:
                            self.send_error(resp.status_code, "Error upstream HLS")
                            return
                        texto = _reescribir_m3u8(resp.text, target_url, referer)
                        with _CACHE_LOCK:
                            _PLAYLIST_CACHE[target_url] = (ahora, texto)
                    cuerpo = texto.encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self.send_header("Content-Length", str(len(cuerpo)))
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(cuerpo)
                    return

                resp = _sesion_hls().get(
                    target_url,
                    headers=cabeceras,
                    impersonate="chrome",
                    timeout=25,
                    stream=True,
                )
                if resp.status_code >= 400:
                    resp.close()
                    self.send_error(resp.status_code, "Error upstream HLS")
                    return

                ctype = resp.headers.get("Content-Type", "video/mp2t")
                clen = resp.headers.get("Content-Length")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                if clen and clen.isdigit():
                    self.send_header("Content-Length", clen)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "public, max-age=3600, immutable")
                self.end_headers()
                try:
                    for chunk in resp.iter_content(chunk_size=262144):
                        if chunk:
                            self.wfile.write(chunk)
                finally:
                    resp.close()
            except Exception as exc:
                logger.warning("Error proxy HLS en %s: %s", target_url, exc)
                with contextlib.suppress(Exception):
                    self.send_error(HTTPStatus.BAD_GATEWAY, "Error proxy HLS")
            return

        self._enviar_json({"error": "Ruta no encontrada"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:  # noqa: N802
        """Atiende POSTs: interacciones + API admin."""
        analizada = urlparse(self.path)
        largo = int(self.headers.get("Content-Length", "0") or "0")

        # ── Admin login (no requiere token) ──────────────────────────
        if analizada.path == "/admin/api/login":
            if largo <= 0 or largo > 4096:
                self._enviar_json({"error": "Cuerpo inválido"}, HTTPStatus.BAD_REQUEST)
                return
            try:
                datos = json.loads(self.rfile.read(largo).decode("utf-8"))
            except Exception:
                self._enviar_json({"error": "JSON inválido"}, HTTPStatus.BAD_REQUEST)
                return
            token = _admin_login(str(datos.get("usuario","")), str(datos.get("contrasena","")))
            if token:
                self._enviar_json({"token": token})
            else:
                self._enviar_json({"error": "Credenciales incorrectas"}, HTTPStatus.UNAUTHORIZED)
            return

        # ── Admin API (requiere token) ────────────────────────────────
        if analizada.path.startswith("/admin/api/"):
            token = _admin_get_token(self)
            if not _admin_session_valid(token):
                self._enviar_json({"error": "No autorizado"}, HTTPStatus.UNAUTHORIZED)
                return
            if largo <= 0 or largo > 1_000_000:
                self._enviar_json({"error": "Cuerpo inválido"}, HTTPStatus.BAD_REQUEST)
                return
            try:
                datos = json.loads(self.rfile.read(largo).decode("utf-8"))
            except Exception:
                self._enviar_json({"error": "JSON inválido"}, HTTPStatus.BAD_REQUEST)
                return
            ruta_admin = analizada.path[len("/admin/api"):]

            if ruta_admin == "/titulo/update":
                tid = datos.get("id")
                if not isinstance(tid, int):
                    self._enviar_json({"error": "id inválido"}, HTTPStatus.BAD_REQUEST)
                    return
                ok = _admin_update_titulo(tid, datos)
                # Invalidar TODOS los cachés
                global _SECCIONES_CACHE, _HERO_CACHE, _EXTRAS_CACHE, _LOGO_CACHE
                _SECCIONES_CACHE = None
                _HERO_CACHE = None
                _EXTRAS_CACHE.clear()
                _LOGO_CACHE.clear()
                self._enviar_json({"ok": ok})
                return

            if ruta_admin == "/titulo/delete":
                tid = datos.get("id")
                if not isinstance(tid, int):
                    self._enviar_json({"error": "id inválido"}, HTTPStatus.BAD_REQUEST)
                    return
                ok = _admin_delete_titulo(tid)
                _SECCIONES_CACHE = None
                _HERO_CACHE = None
                _EXTRAS_CACHE.clear()
                _LOGO_CACHE.clear()
                self._enviar_json({"ok": ok})
                return

            if ruta_admin == "/titulo/add":
                new_id = _admin_add_titulo(datos)
                _SECCIONES_CACHE = None
                _HERO_CACHE = None
                _EXTRAS_CACHE.clear()
                _LOGO_CACHE.clear()
                self._enviar_json({"id": new_id})
                return

            if ruta_admin == "/titulo/import_tmdb":
                tmdb_id = datos.get("tmdb_id")
                tipo_t  = datos.get("tipo", "pelicula")
                tid     = datos.get("id")  # Si existe, actualiza; si no, crea
                if not isinstance(tmdb_id, int):
                    self._enviar_json({"error": "tmdb_id inválido"}, HTTPStatus.BAD_REQUEST)
                    return
                meta = _admin_tmdb_import(tmdb_id, tipo_t)
                if not meta:
                    self._enviar_json({"error": "No se pudo importar de TMDB"}, HTTPStatus.BAD_GATEWAY)
                    return
                if isinstance(tid, int):
                    _admin_update_titulo(tid, meta)
                    self._enviar_json({"ok": True, "id": tid, "data": meta})
                else:
                    new_id = _admin_add_titulo(meta)
                    self._enviar_json({"ok": True, "id": new_id, "data": meta})
                _SECCIONES_CACHE = None
                _HERO_CACHE = None
                _EXTRAS_CACHE.clear()
                _LOGO_CACHE.clear()
                return

            if ruta_admin == "/logout":
                token2 = _admin_get_token(self)
                with _ADMIN_LOCK:
                    _ADMIN_SESSIONS.pop(token2, None)
                self._enviar_json({"ok": True})
                return

            self._enviar_json({"error": "Ruta admin no encontrada"}, HTTPStatus.NOT_FOUND)
            return
        """Atiende interacciones en tiempo real: Me gusta, comentarios y viendo ahora."""
        analizada = urlparse(self.path)
        largo = int(self.headers.get("Content-Length", "0") or "0")
        if largo <= 0 or largo > 65536:
            self._enviar_json({"error": "Cuerpo inválido"}, HTTPStatus.BAD_REQUEST)
            return
        try:
            datos = json.loads(self.rfile.read(largo).decode("utf-8"))
        except Exception:
            self._enviar_json({"error": "JSON inválido"}, HTTPStatus.BAD_REQUEST)
            return

        if analizada.path == "/api/like":
            tid = datos.get("titulo_id")
            if not isinstance(tid, int):
                self._enviar_json({"error": "titulo_id inválido"}, HTTPStatus.BAD_REQUEST)
                return
            self._enviar_json({"likes": _dar_like(tid)})
            return

        if analizada.path == "/api/comentario":
            tid = datos.get("titulo_id")
            autor = str(datos.get("autor") or "Anónimo").strip() or "Anónimo"
            texto = str(datos.get("texto") or "").strip()
            if not isinstance(tid, int) or not texto:
                self._enviar_json({"error": "Datos incompletos"}, HTTPStatus.BAD_REQUEST)
                return
            self._enviar_json({"comentarios": _agregar_comentario(tid, autor, texto)})
            return

        if analizada.path == "/api/viendo":
            tid = datos.get("titulo_id")
            sid = str(datos.get("sid") or self.client_address[0])
            if not isinstance(tid, int):
                self._enviar_json({"error": "titulo_id inválido"}, HTTPStatus.BAD_REQUEST)
                return
            self._enviar_json({"viendo": _registrar_viendo(tid, sid)})
            return

        self._enviar_json({"error": "Ruta no encontrada"}, HTTPStatus.NOT_FOUND)


def main() -> None:
    """Inicia el servidor web."""
    cfg = obtener_configuracion()
    configurar_logging(cfg.log_path, verbose=False)
    puerto = int(os.environ.get("PORT", 8000))
    servidor = ThreadingHTTPServer(("0.0.0.0", puerto), ManejadorAppCine)
    logger.info("Servidor App Cine escuchando en http://0.0.0.0:%d", puerto)

    # Arrancar AutoSync de Cuevana (hilo daemon)
    try:
        iniciar_autosync(cfg)
        logger.info("AutoSync de Cuevana iniciado — escanea novedades cada %d min", 15)
    except Exception as exc:
        logger.warning("No se pudo iniciar AutoSync: %s", exc)

    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        servidor.server_close()


if __name__ == "__main__":
    main()
