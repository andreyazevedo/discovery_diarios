"""Descoberta incremental de edições -> tabela `edicoes` (fila de coleta) no Postgres.

Fontes:
  qd       API do Querido Diário, por município (territory_id). Para cada município guarda
           em `cursores` a última data consultada; a próxima rodada só pede o que veio
           depois disso (menos `--sobreposicao` dias, para pegar edições publicadas com atraso).
  sementes arquivo JSON/JSONL com URLs já conhecidas (ex.: perfis do diagnóstico de escala),
           útil quando a API está fora do ar. Campos usados: territory_id, municipio, uf,
           data, edicao, extra, url.

Edições já existentes (mesma URL) são ignoradas: rodar de novo não duplica nada.

Uso:
  python3 -m pipeline.coletar qd --desde 2026-11-10 --ate 2026-11-16      # todos os municípios, dia a dia
  python3 -m pipeline.coletar qd --municipios lista.csv --desde 2026-11-01  # só alguns municípios
  python3 -m pipeline.coletar sementes /caminho/perfis.jsonl
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import time
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path

from . import db

API = "https://api.queridodiario.org.br"
UA = {"User-Agent": "discovery-diarios-prototipo/0.2"}


def nome_arquivo(territory_id: str | None, data: str | None, url: str) -> str:
    """Nome local estável e único do PDF (vira `arquivo_original` e prefixo do id_ato)."""
    h = hashlib.sha1(url.encode()).hexdigest()[:10]
    return f"qd_{territory_id or 'x'}_{data or 'sem-data'}_{h}.pdf"


def _get_json(url: str, tentativas: int = 8) -> dict:
    ultimo = None
    for i in range(tentativas):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=90) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001
            ultimo = e
            time.sleep(min(60, 3 * 2 ** i))
    raise RuntimeError(f"API indisponível: {ultimo}")


def insere(con, itens: list[dict], fonte: str) -> int:
    novos = 0
    for it in itens:
        cur = con.execute(
            """INSERT INTO edicoes (fonte, url, territory_id, uf, municipio, data_publicacao, edicao,
                                    ind_extra, arquivo)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (url) DO NOTHING""",
            (fonte, it["url"], it.get("territory_id"), it.get("uf"), it.get("municipio"),
             it.get("data"), it.get("edicao"), int(bool(it.get("extra"))),
             nome_arquivo(it.get("territory_id"), it.get("data"), it["url"])))
        novos += cur.rowcount
    con.commit()
    return novos


def descobre_qd(con, municipios: list[dict], desde: date, sobreposicao: int) -> dict:
    tot = dict(municipios=0, novos=0, erros=0)
    for m in municipios:
        tid = m["territory_id"]
        cur = con.execute("SELECT ate FROM cursores WHERE fonte='qd' AND territory_id=%s", (tid,)).fetchone()
        inicio = max(desde, cur["ate"] - timedelta(days=sobreposicao)) if cur else desde
        itens, offset = [], 0
        try:
            while True:
                q = urllib.parse.urlencode(dict(territory_ids=tid, published_since=inicio.isoformat(),
                                                size=100, offset=offset, number_of_excerpts=0,
                                                sort_by="ascending_date"))
                r = _get_json(f"{API}/gazettes?{q}")
                gs = r.get("gazettes", [])
                for g in gs:
                    itens.append(dict(territory_id=g["territory_id"], municipio=g.get("territory_name"),
                                      uf=g.get("state_code"), data=g["date"], edicao=g.get("edition"),
                                      extra=g.get("is_extra_edition"), url=g["url"]))
                offset += len(gs)
                if not gs or offset >= r.get("total_gazettes", 0):
                    break
        except RuntimeError as e:
            tot["erros"] += 1
            print(f"erro {tid}: {e}", flush=True)
            continue
        n = insere(con, itens, "querido_diario")
        con.execute("""INSERT INTO cursores (fonte, territory_id, ate) VALUES ('qd', %s, %s)
                       ON CONFLICT (fonte, territory_id) DO UPDATE SET ate = EXCLUDED.ate, atualizado_em = now()""",
                    (tid, date.today()))
        con.commit()
        tot["municipios"] += 1
        tot["novos"] += n
        print(f"{tid} {m.get('municipio', '')}: {len(itens)} edições, {n} novas", flush=True)
    return tot


def descobre_qd_por_dia(con, desde: date, ate: date, sobreposicao: int) -> dict:
    """Todos os municípios de uma vez, um dia por consulta (a API limita offset a 10 mil).
    O cursor global (territory_id='*') guarda o último dia completo."""
    cur = con.execute("SELECT ate FROM cursores WHERE fonte='qd' AND territory_id='*'").fetchone()
    dia = max(desde, cur["ate"] - timedelta(days=sobreposicao)) if cur else desde
    tot = dict(dias=0, edicoes=0, novos=0, erros=0)
    while dia <= ate:
        itens, offset = [], 0
        try:
            while True:
                q = urllib.parse.urlencode(dict(published_since=dia.isoformat(), published_until=dia.isoformat(),
                                                size=100, offset=offset, number_of_excerpts=0,
                                                sort_by="ascending_date"))
                r = _get_json(f"{API}/gazettes?{q}")
                gs = r.get("gazettes", [])
                itens += [dict(territory_id=g["territory_id"], municipio=g.get("territory_name"),
                               uf=g.get("state_code"), data=g["date"], edicao=g.get("edition"),
                               extra=g.get("is_extra_edition"), url=g["url"]) for g in gs]
                offset += len(gs)
                if not gs or offset >= r.get("total_gazettes", 0):
                    break
        except RuntimeError as e:
            # para aqui: o cursor fica no último dia completo e a próxima rodada retoma deste dia
            tot["erros"] += 1
            print(f"erro {dia}: {e} (interrompido; rode de novo para retomar)", flush=True)
            break
        n = insere(con, itens, "querido_diario")
        con.execute("""INSERT INTO cursores (fonte, territory_id, ate) VALUES ('qd', '*', %s)
                       ON CONFLICT (fonte, territory_id) DO UPDATE SET ate = EXCLUDED.ate, atualizado_em = now()""",
                    (dia,))
        con.commit()
        tot["dias"] += 1
        tot["edicoes"] += len(itens)
        tot["novos"] += n
        print(f"{dia}: {len(itens)} edições, {n} novas", flush=True)
        dia += timedelta(days=1)
    return tot


def le_sementes(caminho: Path) -> list[dict]:
    txt = caminho.read_text(encoding="utf-8")
    linhas = json.loads(txt) if txt.lstrip().startswith("[") else [json.loads(l) for l in txt.splitlines() if l.strip()]
    out = []
    for r in linhas:
        if r.get("status", "ok") != "ok" or not r.get("url", "").lower().endswith(".pdf"):
            continue
        out.append(dict(territory_id=r.get("territory_id"), municipio=r.get("municipio"), uf=r.get("uf"),
                        data=r.get("data"), edicao=r.get("edicao"), extra=r.get("extra") in (True, "True"),
                        url=r["url"]))
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="fonte", required=True)
    a = sub.add_parser("qd")
    a.add_argument("--municipios", type=Path,
                   help="CSV com coluna cod_ibge (ou territory_id); sem ele, consulta todos os municípios dia a dia")
    a.add_argument("--ate", default=date.today().isoformat())
    a.add_argument("--desde", default=(date.today() - timedelta(days=30)).isoformat())
    a.add_argument("--sobreposicao", type=int, default=3)
    a.add_argument("--limite", type=int, default=0)
    s = sub.add_parser("sementes")
    s.add_argument("arquivos", nargs="+", type=Path)
    args = ap.parse_args()

    db.cria_esquema()
    with db.conecta() as con:
        ex = db.abre_execucao(con, f"coletar {args.fonte}", {k: str(v) for k, v in vars(args).items()})
        if args.fonte == "qd" and not args.municipios:
            resumo = descobre_qd_por_dia(con, date.fromisoformat(args.desde), date.fromisoformat(args.ate),
                                         args.sobreposicao)
        elif args.fonte == "qd":
            with open(args.municipios, encoding="utf-8") as f:
                muns = [dict(territory_id=r.get("territory_id") or r["cod_ibge"],
                             municipio=r.get("municipio") or r.get("ente")) for r in csv.DictReader(f)]
            if args.limite:
                muns = muns[: args.limite]
            resumo = descobre_qd(con, muns, date.fromisoformat(args.desde), args.sobreposicao)
        else:
            itens = [it for p in args.arquivos for it in le_sementes(p)]
            resumo = dict(lidos=len(itens), novos=insere(con, itens, "querido_diario"))
        db.fecha_execucao(con, ex, resumo)
        con.commit()
    print(resumo)


if __name__ == "__main__":
    main()
