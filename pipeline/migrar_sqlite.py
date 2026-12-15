"""Copia um atos.sqlite gerado por `pipeline.run` (protótipo) para o Postgres.

Cada diário do SQLite vira uma edição `processado` (fonte = 'sqlite:<grupo>') na fila, com
seus atos. Rodar de novo substitui os atos daquele diário (idempotente).

Uso:
  python3 -m pipeline.migrar_sqlite data/final/atos.sqlite
"""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

from . import db
from .lote import grava


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("sqlite", type=Path)
    args = ap.parse_args()
    db.cria_esquema()
    src = sqlite3.connect(args.sqlite)
    src.row_factory = sqlite3.Row
    n_d = n_a = 0
    with db.conecta() as con:
        ex = db.abre_execucao(con, "migrar_sqlite", {"arquivo": str(args.sqlite)})
        for d in map(dict, src.execute("SELECT * FROM diarios")):
            url = d.get("url_origem") or f"local:data/raw/{d['arquivo_original']}"
            r = con.execute(
                """INSERT INTO edicoes (fonte, url, uf, municipio, esfera, data_publicacao, edicao, ind_extra,
                                        arquivo, status)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'processando')
                   ON CONFLICT (url) DO NOTHING RETURNING *""",
                (f"sqlite:{d['grupo']}", url, d["uf"], d["municipio"], d["esfera"], d["data_publicacao"],
                 d["edicao"], d["ind_extra"], d["arquivo_original"])).fetchone()
            if r is None:  # já existe: só substitui se veio de uma migração anterior
                r = con.execute("SELECT * FROM edicoes WHERE url = %s AND fonte LIKE 'sqlite:%%'", (url,)).fetchone()
                if r is None:
                    print(f"pulado (já coletado pelo lote): {d['arquivo_original']}")
                    continue
            atos = [dict(a) for a in src.execute("SELECT * FROM atos WHERE arquivo_original = ?",
                                                 (d["arquivo_original"],))]
            grava(con, r, d, atos, "sqlite")
            n_d += 1
            n_a += len(atos)
        db.fecha_execucao(con, ex, {"diarios": n_d, "atos": n_a})
        con.commit()
    print(f"{n_d} diários, {n_a} atos copiados")


if __name__ == "__main__":
    main()
