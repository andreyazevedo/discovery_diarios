"""Processa em lote a fila `edicoes` do Postgres: baixa o PDF, extrai, segmenta e grava os atos.

Incremental: só pega edições `pendente` (e `erro` com menos de --max-tentativas). Edições
`processado` não são refeitas, a não ser com --desatualizados (versão do extrator mudou) ou
--reprocessar. Cada edição é gravada numa transação: os atos antigos dela são apagados e
os novos inseridos, então reprocessar é idempotente.

Vários processos (ou máquinas) podem rodar ao mesmo tempo contra o mesmo banco: a fila é
consumida com SELECT ... FOR UPDATE SKIP LOCKED.

Uso:
  python3 -m pipeline.lote --workers 3
  python3 -m pipeline.lote --workers 3 --limite 50 --manter-pdf   # depuração
"""

from __future__ import annotations

import os

# Cada worker já é um processo; o Tesseract multithread só disputa os mesmos núcleos.
# Medido: 1 thread por OCR deu ~9% a mais de vazão com 4 workers em 4 núcleos.
os.environ.setdefault("OMP_THREAD_LIMIT", "1")

import argparse  # noqa: E402
import hashlib  # noqa: E402
import json
import multiprocessing as mp
import shutil
import signal
import time
import traceback
import urllib.request
from datetime import date
from pathlib import Path

from psycopg.types.json import Jsonb

from . import db
from .run import INT, RAIZ, processa

PDFS = RAIZ / "data/tmp_pdf"  # só durante o processamento; a referência permanente é a URL de origem
UA = {"User-Agent": "discovery-diarios-prototipo/0.2"}
ARQS_VERSAO = ("extrair.py", "segmentar.py", "campos.py", "run.py")


def versao_extrator() -> str:
    h = hashlib.sha1()
    for nome in ARQS_VERSAO:
        h.update((Path(__file__).parent / nome).read_bytes())
    return h.hexdigest()[:12]


class Estourou(Exception):
    pass


def _alarme(*_):
    raise Estourou("tempo limite por diário estourado")


def baixa(url: str, destino: Path, _redirecionou: bool = False) -> tuple[int, str]:
    if not (destino.exists() and destino.stat().st_size > 0):
        destino.parent.mkdir(parents=True, exist_ok=True)
        tmp = destino.with_suffix(".part")
        for i in range(4):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=180) as r, \
                        open(tmp, "wb") as f:
                    shutil.copyfileobj(r, f)
                break
            except Exception:  # noqa: BLE001
                if i == 3:
                    raise
                time.sleep(2 ** (i + 1))
        tmp.rename(destino)
    dados = destino.read_bytes()
    # alguns arquivos do Querido Diário (ex.: municípios do RJ) guardam só o link do PDF original
    if not _redirecionou and len(dados) < 2000 and dados.strip().startswith(b"http"):
        destino.unlink()
        return baixa(dados.decode().strip(), destino, _redirecionou=True)
    # PDF assinado em envelope PKCS#7/CMS (.p7s, ex.: KingPage): o PDF vem inteiro dentro do envelope
    i = dados.find(b"%PDF", 0, 65536)
    if i > 0 and dados[0] == 0x30:
        dados = dados[i:dados.rfind(b"%%EOF") + 5]
        destino.write_bytes(dados)
    if not dados.startswith(b"%PDF"):
        raise ValueError("arquivo baixado não é PDF")
    return len(dados), hashlib.sha256(dados).hexdigest()


def _data(s) -> date | None:
    try:
        d = date.fromisoformat(str(s)[:10])
        return d if 1900 < d.year < 2100 else None
    except (TypeError, ValueError):
        return None


def _sem_nul(v):
    return v.replace("\x00", "") if isinstance(v, str) else v


def grava(con, ed: dict, diario: dict, atos: list[dict], versao: str) -> None:
    eid = ed["id"]
    with con.transaction():
        con.execute("DELETE FROM atos WHERE edicao_id = %s", (eid,))
        con.execute("DELETE FROM diarios WHERE edicao_id = %s", (eid,))
        diario = dict(diario, edicao_id=eid, versao_extrator=versao,
                      data_publicacao=_data(diario["data_publicacao"]))
        cols = list(diario)
        con.execute(f"INSERT INTO diarios ({','.join(cols)}) VALUES ({','.join(['%s'] * len(cols))})",
                    [_sem_nul(diario[c]) for c in cols])
        cols = ["edicao_id"] + db.COLUNAS_ATO
        linhas = []
        for a in atos:
            a = dict(a, edicao_id=eid, data_publicacao=_data(a["data_publicacao"]), data_ato=_data(a["data_ato"]),
                     assinantes=Jsonb(json.loads(a["assinantes"] or "[]")))
            linhas.append([_sem_nul(a[c]) for c in cols])
        with con.cursor() as cur:
            cur.executemany(f"INSERT INTO atos ({','.join(cols)}) VALUES ({','.join(['%s'] * len(cols))})", linhas)
        con.execute("""UPDATE edicoes SET status='processado', erro=NULL, versao_extrator=%s,
                       seg_processo=%s, atualizado_em=now() WHERE id=%s""",
                    (versao, diario["segundos"], eid))


def pega_proxima(con, max_tent: int) -> dict | None:
    with con.transaction():
        r = con.execute(
            """SELECT * FROM edicoes
               WHERE status = 'pendente'
                  OR (status = 'erro' AND tentativas < %s
                      AND atualizado_em < now() - interval '10 minutes')  -- não insiste na mesma rodada
               ORDER BY status DESC, data_publicacao DESC NULLS LAST, id
               LIMIT 1 FOR UPDATE SKIP LOCKED""", (max_tent,)).fetchone()
        if r:
            con.execute("UPDATE edicoes SET status='processando', tentativas=tentativas+1, atualizado_em=now() "
                        "WHERE id=%s", (r["id"],))
    return r


def worker(wid: int, args, versao: str, cota: mp.Value) -> None:
    signal.signal(signal.SIGALRM, _alarme)
    con = db.conecta()
    while True:
        with cota.get_lock():
            if args.limite and cota.value >= args.limite:
                break
            cota.value += 1
        ed = pega_proxima(con, args.max_tentativas)
        if not ed:
            break
        pdf = PDFS / ed["arquivo"]
        t0 = time.time()
        try:
            nbytes, sha = baixa(ed["url"], pdf)
            t_down = time.time() - t0
            if ed["sha256"] and ed["sha256"] != sha:
                print(f"[w{wid}] aviso: {ed['arquivo']} mudou na origem desde a última coleta", flush=True)
            con.execute("""UPDATE edicoes SET bytes=%s, sha256=%s, seg_download=%s,
                           origem_mudou = (sha256 IS NOT NULL AND sha256 <> %s) WHERE id=%s""",
                        (nbytes, sha, round(t_down, 2), sha, ed["id"]))
            con.commit()
            d = dict(caminho=pdf, grupo=ed["fonte"], nome=f"{ed['municipio']}/{ed['uf']}",
                     data_publicacao=str(ed["data_publicacao"]), edicao=ed["edicao"], ind_extra=ed["ind_extra"],
                     esfera=ed["esfera"], uf=ed["uf"], municipio=ed["municipio"], url_origem=ed["url"])
            signal.alarm(args.tempo_limite)
            try:
                diario, atos = processa(d, extrair=True)
            finally:
                signal.alarm(0)
            if not diario["n_paginas"]:
                raise ValueError("PDF sem páginas legíveis (arquivo truncado/corrompido na fonte)")
            grava(con, ed, diario, atos, versao)
            print(f"[w{wid}] ok   {ed['arquivo'][:48]:48} pág={diario['n_paginas']:4} atos={diario['n_atos']:4} "
                  f"{diario['segmentador']:8} down={t_down:.1f}s proc={diario['segundos']}s", flush=True)
        except Exception as e:  # noqa: BLE001
            con.rollback()
            msg = f"{type(e).__name__}: {e}"[:500]
            con.execute("UPDATE edicoes SET status='erro', erro=%s, atualizado_em=now() WHERE id=%s",
                        (msg + "\n" + traceback.format_exc()[-1500:], ed["id"]))
            con.commit()
            print(f"[w{wid}] ERRO {ed['arquivo'][:48]:48} {msg}", flush=True)
        finally:
            if not args.manter_int:
                shutil.rmtree(INT / pdf.stem, ignore_errors=True)
            if not args.manter_pdf:
                pdf.unlink(missing_ok=True)
    con.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--limite", type=int, default=0, help="máximo de edições nesta rodada (0 = todas)")
    ap.add_argument("--max-tentativas", type=int, default=3)
    ap.add_argument("--tempo-limite", type=int, default=900, help="segundos por diário")
    ap.add_argument("--desatualizados", action="store_true",
                    help="recoloca na fila os processados com versão do extrator diferente da atual")
    ap.add_argument("--reprocessar", action="store_true", help="recoloca tudo na fila")
    ap.add_argument("--manter-int", action="store_true", help="guarda data/int depois de gravar (depuração)")
    ap.add_argument("--manter-pdf", action="store_true",
                    help="guarda a cópia do PDF (depuração). Por padrão o PDF só existe durante o processamento: "
                         "o banco guarda a URL de origem, o sha256 e o tamanho")
    args = ap.parse_args()

    db.cria_esquema()
    versao = versao_extrator()
    # PDFs deixados por um worker que morreu no meio (o normal é apagar logo após gravar)
    for f in PDFS.glob("*"):
        if time.time() - f.stat().st_mtime > 2 * args.tempo_limite:
            f.unlink(missing_ok=True)
    with db.conecta() as con:
        # edições presas em 'processando' por um worker que morreu
        con.execute("UPDATE edicoes SET status='pendente' WHERE status='processando' "
                    "AND atualizado_em < now() - interval '1 hour'")
        if args.reprocessar:
            con.execute("UPDATE edicoes SET status='pendente', tentativas=0 WHERE status IN ('processado','erro')")
        elif args.desatualizados:
            con.execute("UPDATE edicoes SET status='pendente', tentativas=0 "
                        "WHERE status='processado' AND versao_extrator IS DISTINCT FROM %s", (versao,))
        fila = con.execute("SELECT count(*) n FROM edicoes WHERE status='pendente'").fetchone()["n"]
        ex = db.abre_execucao(con, "lote", dict(vars(args), versao=versao, fila=fila))
        con.commit()
    print(f"versão do extrator {versao}; {fila} edições pendentes", flush=True)

    t0 = time.time()
    cota = mp.Value("i", 0)
    procs = [mp.Process(target=worker, args=(i, args, versao, cota)) for i in range(args.workers)]
    for p in procs:
        p.start()
    for p in procs:
        p.join()

    with db.conecta() as con:
        st = {r["status"]: r["n"] for r in con.execute("SELECT status, count(*) n FROM edicoes GROUP BY 1")}
        resumo = dict(segundos=round(time.time() - t0, 1), status=st)
        db.fecha_execucao(con, ex, resumo)
        con.commit()
    print(resumo)


if __name__ == "__main__":
    main()
