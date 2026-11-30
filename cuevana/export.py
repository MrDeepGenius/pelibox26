"""Exportación de datos desde SQLite hacia archivos JSON y CSV."""

from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path
from typing import Literal

from cuevana.db import consultar_titulos_para_exportar
from cuevana.models import TipoTitulo

FormatoExport = Literal["json", "csv"]


def exportar_datos(
    conn: sqlite3.Connection,
    formato: FormatoExport,
    salida: Path,
    tipo: TipoTitulo | None = None,
    con_fuentes: bool = False,
) -> int:
    """Exporta los títulos consultados a JSON o CSV y devuelve la cantidad de filas."""
    datos = consultar_titulos_para_exportar(conn, tipo=tipo, con_fuentes=con_fuentes)
    salida.parent.mkdir(parents=True, exist_ok=True)

    if formato == "json":
        salida.write_text(
            json.dumps(datos, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return len(datos)

    campos_base = [
        "id",
        "slug",
        "tipo",
        "url",
        "titulo",
        "titulo_original",
        "sinopsis",
        "anio",
        "duracion",
        "nota",
        "poster",
        "tmdb_id",
        "actualizado_en",
    ]
    if con_fuentes:
        campos_base.append("fuentes")

    with salida.open("w", encoding="utf-8", newline="") as fh:
        escritor = csv.DictWriter(fh, fieldnames=campos_base, extrasaction="ignore")
        escritor.writeheader()
        for fila in datos:
            registro = dict(fila)
            if con_fuentes:
                registro["fuentes"] = json.dumps(registro.get("fuentes", []), ensure_ascii=False)
            escritor.writerow(registro)

    return len(datos)
