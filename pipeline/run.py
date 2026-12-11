"""Roda o pipeline de ponta a ponta: PDF -> data/int -> SQLite em data/final.

Uso:
  python -m pipeline.run                 # todos os diários do Executivo em data/raw (+ amostra_qd)
  python -m pipeline.run --so-segmentar  # reaproveita data/int já extraído
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import time
from pathlib import Path

from . import campos
from .extrair import carrega, extrai_pdf
from .segmentar import RE_KW, _entidade_info, segmenta

RAIZ = Path(__file__).resolve().parents[1]
RAW, INT, FINAL = RAIZ / "data/raw", RAIZ / "data/int", RAIZ / "data/final"

# Diários do repositório (amostra original). TCs ficam de fora: escopo = Poder Executivo.
REPO = {
    "2025_12_30_ASSINADO_do1.pdf": dict(esfera="federal", uf=None, municipio=None, nome="DOU Seção 1"),
    "2026-01-05_ed-3.pdf": dict(esfera="municipal", uf="SP", municipio="São Paulo", nome="DOM São Paulo"),
    "2026-01-05_ed-4090.pdf": dict(esfera="municipal", uf="SC", municipio="Florianópolis", nome="DOM Florianópolis"),
    "2026-01-07_ed-7321.pdf": dict(esfera="municipal", uf="AL", municipio="Maceió", nome="DOE Maceió"),
    "2026-01-07_ed-8695.pdf": dict(esfera="municipal", uf="GO", municipio="Goiânia", nome="DOM Goiânia"),
    "2026-01-08_ed-51260.pdf": dict(esfera="estadual", uf="AL", municipio=None, nome="DOE Alagoas"),
    "2026-01-09_ed-001_edicao-extra-a.pdf": dict(esfera="distrital", uf="DF", municipio=None, nome="DODF", extra=True),
    "2026-01-09_ed-3526.pdf": dict(esfera="municipal", uf="SP", municipio=None, nome="DOM-SP (APM)"),
    "2026-01-09_ed-35620.pdf": dict(esfera="estadual", uf="AM", municipio=None, nome="DOE Amazonas"),
    "2026-01-17_ed-7422.pdf": dict(esfera="municipal", uf="MG", municipio="Belo Horizonte", nome="DOM BH"),
    "2026-02-06_ed-15365.pdf": dict(esfera="municipal", uf="PA", municipio="Belém", nome="DOM Belém"),
}

COLUNAS = [
    "id_ato", "arquivo_original", "data_publicacao", "edicao", "ind_extra", "esfera", "poder", "uf",
    "municipio", "ente_consolidado", "orgao", "tipo_ato", "subtipo_ato", "rotulo_original", "numero_ato",
    "data_ato", "ementa", "texto_ato", "pagina_inicial", "pagina_final", "assinantes", "numero_processo",
    "entidade_cabecalho", "publicado_por", "codigo_identificador", "segmentador", "alertas", "n_chars",
]

DDL = f"""
CREATE TABLE IF NOT EXISTS diarios (
  arquivo_original TEXT PRIMARY KEY, grupo TEXT, nome TEXT, data_publicacao TEXT, edicao TEXT,
  ind_extra INTEGER, esfera TEXT, uf TEXT, municipio TEXT, ente_consolidado TEXT, url_origem TEXT,
  n_paginas INTEGER, paginas_multicoluna INTEGER, paginas_ocr INTEGER, n_bookmarks INTEGER,
  produtor TEXT, segmentador TEXT, n_atos INTEGER, chars_total INTEGER, chars_em_atos INTEGER,
  segundos REAL
);
CREATE TABLE IF NOT EXISTS atos (
  {", ".join(c + (" TEXT PRIMARY KEY" if c == "id_ato" else " INTEGER" if c in ("ind_extra", "pagina_inicial", "pagina_final", "n_chars") else " TEXT") for c in COLUNAS)},
  FOREIGN KEY (arquivo_original) REFERENCES diarios(arquivo_original)
);
CREATE INDEX IF NOT EXISTS ix_atos_tipo ON atos(tipo_ato);
CREATE INDEX IF NOT EXISTS ix_atos_mun ON atos(uf, municipio);
"""


def lista_diarios() -> list[dict]:
    out = []
    for nome, info in REPO.items():
        p = RAW / nome
        if not p.exists():
            continue
        m = re.match(r"(\d{4})[-_](\d{2})[-_](\d{2})", nome)
        ed = re.search(r"ed-0*(\d+)", nome)
        out.append(dict(caminho=p, grupo="repo", data_publicacao=f"{m[1]}-{m[2]}-{m[3]}",
                        edicao=ed[1] if ed else None, ind_extra=int(bool(info.get("extra"))),
                        url_origem=None, **{k: v for k, v in info.items() if k != "extra"}))
    man = RAW / "amostra_qd/manifesto.json"
    if man.exists():
        for r in json.loads(man.read_text(encoding="utf-8")):
            out.append(dict(caminho=RAW / "amostra_qd" / r["arquivo"], grupo=r["grupo"],
                            nome=f"{r['municipio']}/{r['uf']}", data_publicacao=r["data"],
                            edicao=r.get("edicao"), ind_extra=int(r.get("extra") in (True, "True")),
                            esfera="municipal", uf=r["uf"], municipio=r["municipio"],
                            url_origem=r["url"]))
    return out


def _numero_no_corpo(a) -> str | None:
    """Delimitador genérico ("Despacho | Documento: N"): o número do ato, quando existe,
    vem no 1º título do corpo ("PORTARIA Nº 12/2026")."""
    if "delimitador" not in a.parser:
        return None
    for l in a.linhas[a.corpo_inicio:a.corpo_inicio + 4]:
        if RE_KW.match(l.texto) and (n := campos.numero(l.texto)):
            return n
    return None


def processa(d: dict, extrair: bool = True) -> tuple[dict, list[dict]]:
    t0 = time.time()
    pasta = INT / d["caminho"].stem
    if extrair or not (pasta / "meta.json").exists():
        extrai_pdf(d["caminho"], pasta)
    meta, linhas = carrega(pasta)
    seg, brutos, _desc = segmenta(linhas, meta)

    # diário consolidado? (SIGPub com mais de um município nos cabeçalhos)
    ente_consolidado = None
    if seg == "sigpub":
        muns = {_entidade_info(a.entidade)[0] for a in brutos if a.entidade}
        muns.discard(None)
        url = " ".join(meta["cabecalho_rodape"]["padroes_removidos"])
        m = re.search(r"diariomunicipal\.com\.br/(\w+)", url)
        if len(muns) > 1 or any(a.entidade and re.search(r"CONS[OÓ]RCIO", a.entidade, re.I) for a in brutos):
            ente_consolidado = (m[1].upper() if m else "SIGPub")
        if d["grupo"] == "repo" and d["caminho"].name == "2026-01-09_ed-3526.pdf":
            ente_consolidado = "APM"

    linhas_atos = []
    for i, a in enumerate(brutos, 1):
        texto = a.texto
        tipo, sub = campos.classifica(a.titulo, texto)
        mun_cab, poder_cab = _entidade_info(a.entidade)
        if seg == "sigpub":
            municipio = mun_cab if a.entidade else (d["municipio"] if not ente_consolidado else None)
            poder = poder_cab
        else:
            municipio = d["municipio"]
            poder = a.poder
        if tipo in {"sumario_indice", "expediente"}:
            a.alertas.append("nao_ato")
        linhas_atos.append(dict(
            id_ato=f"{d['caminho'].stem}_{i:04d}",
            arquivo_original=d["caminho"].name,
            data_publicacao=d["data_publicacao"], edicao=d.get("edicao"), ind_extra=d["ind_extra"],
            esfera=d["esfera"], poder=poder, uf=d["uf"], municipio=municipio,
            ente_consolidado=ente_consolidado,
            orgao=a.orgao or a.entidade,
            tipo_ato=tipo, subtipo_ato=sub, rotulo_original=a.titulo[:300],
            numero_ato=campos.numero(a.titulo) or _numero_no_corpo(a), data_ato=campos.data_ato(a.titulo, texto),
            ementa=campos.ementa(tipo, a.paragrafos_corpo()),
            texto_ato=texto, pagina_inicial=a.pagina_inicial, pagina_final=a.pagina_final,
            assinantes=json.dumps(campos.assinantes([l.texto for l in a.linhas]), ensure_ascii=False),
            numero_processo=campos.numero_processo(texto),
            entidade_cabecalho=a.entidade, publicado_por=a.publicado_por,
            codigo_identificador=a.codigo_identificador, segmentador=seg,
            alertas=",".join(a.alertas) or None, n_chars=len(texto),
        ))
    chars_total = sum(len(l.texto) for l in linhas)
    diario = dict(
        arquivo_original=d["caminho"].name, grupo=d["grupo"], nome=d["nome"],
        data_publicacao=d["data_publicacao"], edicao=d.get("edicao"), ind_extra=d["ind_extra"],
        esfera=d["esfera"], uf=d["uf"], municipio=d["municipio"], ente_consolidado=ente_consolidado,
        url_origem=d.get("url_origem"), n_paginas=meta["n_paginas"],
        paginas_multicoluna=meta["paginas_multicoluna"], paginas_ocr=len(meta["paginas_ocr"]),
        n_bookmarks=meta["n_bookmarks"], produtor=meta["produtor"], segmentador=seg,
        n_atos=len(linhas_atos), chars_total=chars_total,
        chars_em_atos=sum(r["n_chars"] for r in linhas_atos), segundos=round(time.time() - t0, 1))
    return diario, linhas_atos


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--so-segmentar", action="store_true")
    ap.add_argument("--filtro", default="")
    args = ap.parse_args()
    FINAL.mkdir(parents=True, exist_ok=True)
    db = FINAL / "atos.sqlite"
    if db.exists():
        db.unlink()
    con = sqlite3.connect(db)
    con.executescript(DDL)
    for d in lista_diarios():
        if args.filtro not in d["caminho"].name:
            continue
        diario, atos = processa(d, extrair=not args.so_segmentar)
        con.execute(f"INSERT INTO diarios ({','.join(diario)}) VALUES ({','.join('?' * len(diario))})",
                    list(diario.values()))
        con.executemany(f"INSERT INTO atos ({','.join(COLUNAS)}) VALUES ({','.join('?' * len(COLUNAS))})",
                        [[a[c] for c in COLUNAS] for a in atos])
        con.commit()
        print(f"{diario['arquivo_original'][:55]:55} {diario['segmentador']:9} pág={diario['n_paginas']:4} "
              f"atos={diario['n_atos']:4} cobertura={diario['chars_em_atos'] / max(diario['chars_total'], 1):.0%} "
              f"{diario['segundos']}s", flush=True)
    con.close()


if __name__ == "__main__":
    main()
