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
import random
import time
import urllib.parse
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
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
    """GET com novas tentativas: a API do QD devolve 520/503 e estoura o tempo com frequência.
    Espera exponencial com variação aleatória (para os workers não baterem juntos) e respeita
    Retry-After quando vem um 429."""
    ultimo = None
    for i in range(tentativas):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            ultimo = e
            if e.code in (400, 404, 422):
                break
            espera = float(e.headers.get("Retry-After") or 0) if e.code == 429 else 0
        except Exception as e:  # noqa: BLE001
            ultimo, espera = e, 0
        time.sleep(max(espera, min(90, 3 * 2 ** i) * random.uniform(0.5, 1.5)))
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


def _pagina(dia: date, offset: int) -> dict:
    q = urllib.parse.urlencode(dict(published_since=dia.isoformat(), published_until=dia.isoformat(),
                                    size=100, offset=offset, number_of_excerpts=0, sort_by="ascending_date"))
    return _get_json(f"{API}/gazettes?{q}")


def _baixa_dia(dia: date, paralelo_paginas: int) -> list[dict]:
    """Todas as edições de um dia: a 1ª página diz o total; as demais vão em paralelo."""
    r = _pagina(dia, 0)
    gs = list(r.get("gazettes", []))
    total = min(r.get("total_gazettes", 0), 10_000)
    if total > len(gs):
        with ThreadPoolExecutor(paralelo_paginas) as ex:
            for rr in ex.map(lambda off: _pagina(dia, off), range(len(gs), total, 100)):
                gs += rr.get("gazettes", [])
    return [dict(territory_id=g["territory_id"], municipio=g.get("territory_name"), uf=g.get("state_code"),
                 data=g["date"], edicao=g.get("edition"), extra=g.get("is_extra_edition"), url=g["url"])
            for g in gs]


def descobre_qd_por_dia(con, desde: date, ate: date, sobreposicao: int, workers: int = 4) -> dict:
    """Todos os municípios, um dia por vez (a API limita offset a 10 mil), vários dias em paralelo.

    Cada dia concluído vai para `dias_coletados`; a próxima rodada só pede os dias que faltam
    no intervalo e, de novo, os últimos `sobreposicao` dias antes de hoje (edições que o QD
    raspa com atraso). Um dia que falhar fica de fora da tabela e é tentado na próxima rodada."""
    feitos = {r["dia"] for r in con.execute(
        "SELECT dia FROM dias_coletados WHERE fonte='qd' AND dia BETWEEN %s AND %s", (desde, ate))}
    recentes = date.today() - timedelta(days=sobreposicao)
    dias = [desde + timedelta(days=i) for i in range((ate - desde).days + 1)]
    dias = [d for d in dias if d not in feitos or d >= recentes]
    tot = dict(dias_pedidos=len(dias), dias_ok=0, edicoes=0, novos=0, dias_com_erro=[])
    print(f"{len(dias)} dias a consultar ({len(feitos)} já coletados no intervalo)", flush=True)
    with ThreadPoolExecutor(workers) as ex:
        futs = {ex.submit(_baixa_dia, d, 2): d for d in dias}
        for f in as_completed(futs):
            dia = futs[f]
            try:
                itens = f.result()
            except RuntimeError as e:
                tot["dias_com_erro"].append(dia.isoformat())
                print(f"erro {dia}: {e} (fica para a próxima rodada)", flush=True)
                continue
            n = insere(con, itens, "querido_diario")
            con.execute("""INSERT INTO dias_coletados (fonte, dia, n_edicoes) VALUES ('qd', %s, %s)
                           ON CONFLICT (fonte, dia) DO UPDATE SET n_edicoes = EXCLUDED.n_edicoes,
                           concluido_em = now()""", (dia, len(itens)))
            con.commit()
            tot["dias_ok"] += 1
            tot["edicoes"] += len(itens)
            tot["novos"] += n
            print(f"{dia}: {len(itens)} edições, {n} novas", flush=True)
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
    a.add_argument("--workers", type=int, default=4, help="dias consultados em paralelo")
    s = sub.add_parser("sementes")
    s.add_argument("arquivos", nargs="+", type=Path)
    args = ap.parse_args()

    db.cria_esquema()
    with db.conecta() as con:
        ex = db.abre_execucao(con, f"coletar {args.fonte}", {k: str(v) for k, v in vars(args).items()})
        if args.fonte == "qd" and not args.municipios:
            resumo = descobre_qd_por_dia(con, date.fromisoformat(args.desde), date.fromisoformat(args.ate),
                                         args.sobreposicao, args.workers)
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
