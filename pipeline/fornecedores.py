"""Descoberta de edições nos sites de prefeituras feitos pelos maiores fornecedores -> fila `edicoes`.

Cobre os quatro maiores fornecedores de sites de prefeitura que ficam fora do Querido Diário
(mapa em data/ref/municipios_fornecedores.csv, gerado a partir de mapa_fontes/fornecedores_sites.csv):

  instar     módulo /portal/diario-oficial (listagem paginada por datas, 50 por página).
             O link de download é cifrado por sessão; o coletor o resolve para o PDF final
             (/uploads/...pdf), que é estável e é o que vai para a fila.
  nucleogov  sistema de diário separado (dom.<município>.gov.br, diariooficial.<...>) com API
             JSON aberta: /api/diarios?page=N; PDFs no S3 da NucleoGov.
  kingpage   módulo /diario-oficial-eletronico (busca por intervalo de datas; download/<id>
             redireciona para o PDF).
  cr2        sites WordPress sem módulo padrão de diário: usa a API REST de mídia do WordPress
             (/wp-json/wp/v2/media, PDFs cujo título/arquivo parece diário oficial).

Cada município termina com um status em `fontes_municipio` (tabela própria deste módulo):
  ok            módulo encontrado (com ou sem edições na janela; ver ultima_publicacao)
  sem_modulo    o site não tem o módulo do fornecedor (o diário costuma estar em outra
                plataforma: ver `destino`, deduzido dos links de diário do mapa)
  coberto_qd    município já coletado via Querido Diário: não é consultado (evita duplicar)
  erro          site fora do ar, bloqueio, TLS etc. (detalhe em `detalhe`)

Não duplica o QD: municípios com edições do QD no banco são pulados, e uma edição de
fornecedor cuja (município, data) já existe no banco por outra fonte também é descartada.
A fila guarda só o link da fonte original; o PDF é baixado pelo lote e pode ser apagado
depois de processado (`python3 -m pipeline.lote --apagar-pdf`).

Uso:
  python3 -m pipeline.fornecedores --desde 2026-11-16 --ate 2026-12-15
  python3 -m pipeline.fornecedores --fornecedor Instar --limite 20 --threads 8
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path

from . import db

RAIZ = Path(__file__).resolve().parent.parent
MAPA = RAIZ / "data/ref/municipios_fornecedores.csv"
UA = {"User-Agent": "Mozilla/5.0 (compatible; discovery-diarios-prototipo/0.2)"}

DDL = """
CREATE TABLE IF NOT EXISTS fontes_municipio (
  fonte             text NOT NULL,
  territory_id      text NOT NULL,
  municipio         text,
  uf                text,
  status            text NOT NULL,          -- ok | sem_modulo | coberto_qd | erro
  destino           text,                   -- onde o diário parece estar, quando não é no módulo
  detalhe           text,
  url_modulo        text,
  ultima_publicacao date,
  edicoes_janela    int,
  novas             int,
  verificado_em     timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (fonte, territory_id)
);
"""


class SemModulo(Exception):
    pass


# --------------------------------------------------------------------------- HTTP

def _get(url: str, tentativas: int = 3, timeout: int = 40, aceita_404: bool = False) -> tuple[int, str, bytes]:
    """GET simples; devolve (status, url_final, corpo). 404/410 não são repetidos."""
    ultimo = None
    for i in range(tentativas):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
                return r.status, r.geturl(), r.read()
        except urllib.error.HTTPError as e:
            if e.code in (404, 410) or (aceita_404 and e.code < 500):
                return e.code, url, b""
            ultimo = e
        except Exception as e:  # noqa: BLE001
            ultimo = e
        time.sleep(1.5 * (i + 1))
    raise ConnectionError(f"{type(ultimo).__name__}: {ultimo}"[:300])


def _texto(b: bytes) -> str:
    return html.unescape(b.decode("utf-8", errors="replace"))


def _base(site: str) -> str:
    p = urllib.parse.urlparse(site)
    return f"{p.scheme or 'https'}://{p.netloc}"


MESES = {m: i + 1 for i, m in enumerate(
    ["janeiro", "fevereiro", "marco", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro",
     "novembro", "dezembro"])}


def _dmy(s: str) -> date | None:
    """dd/mm/aaaa, dd-mm-aaaa, dd.mm.aaaa ou "04 de novembro de 2026" (também com hífens)."""
    s = (s or "").lower().replace("ç", "c")
    m = re.search(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", s)
    if not m:
        m2 = re.search(r"(\d{1,2})[\s_-]+de[\s_-]+([a-z]+)[\s_-]+de[\s_-]+(\d{4})", s)
        if not m2 or m2.group(2) not in MESES:
            return None
        try:
            return date(int(m2.group(3)), MESES[m2.group(2)], int(m2.group(1)))
        except ValueError:
            return None
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


def _janelas(desde: date, ate: date, dias: int):
    d = desde
    while d <= ate:
        yield d, min(ate, d + timedelta(days=dias - 1))
        d += timedelta(days=dias)


# --------------------------------------------------------------------------- Instar

def instar(m: dict, desde: date, ate: date) -> dict:
    base = _base(m["site"])
    fmt = lambda d: d.strftime("%d-%m-%Y")  # noqa: E731
    itens, vistos = [], set()
    url_mod = f"{base}/portal/diario-oficial"
    for pag in range(1, 60):
        st, _, corpo = _get(f"{url_mod}/{pag}/{fmt(desde)}/{fmt(ate)}/0/0/")
        s = _texto(corpo)
        if pag == 1 and (st != 200 or "diario_oficial" not in s):
            raise SemModulo(f"HTTP {st}" if st != 200 else "página sem módulo de diário")
        blocos = s.split("dof_publicacao_diario sw_item_listagem")[1:]
        novos = 0
        for b in blocos:
            t = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", b))
            ver = re.search(r'href="/portal/diario-oficial/ver/(\d+)', b)
            chave = ver.group(1) if ver else t[:80]
            if chave in vistos:
                continue
            vistos.add(chave)
            novos += 1
            ed = re.search(r"Edição nº ([^ ]+)", t)
            dl = re.search(r'data-href="([^"]+)"', b)
            dt = _dmy((re.search(r"Postagem: (\S+)", t) or [None, ""])[1])
            if not dl:
                continue
            itens.append(dict(edicao=ed.group(1) if ed else None, data=dt, extra=bool(ed and "-" in ed.group(1)),
                              url=base + dl.group(1), ver=chave))
        if novos == 0 or len(blocos) < 50:
            break
    # o link de download é cifrado por sessão: resolve para o PDF final (estável)
    for it in itens:
        st, final, corpo = _get(it["url"])
        if corpo[:4] == b"%PDF":
            it["url"] = final
            continue
        r = re.search(rb"url=([^\"'>]+\.pdf)", corpo, re.I)
        it["url"] = urllib.parse.urljoin(base + "/", r.group(1).decode().strip()) if r else None
    itens = [i for i in itens if i["url"]]
    ultima = max((i["data"] for i in itens if i["data"]), default=None)
    if not ultima:  # nada na janela: quando foi a última edição?
        try:
            st, _, corpo = _get(f"{base}/portal/dados-abertos/diario-oficial/{ate.year}")
            dados = json.loads(corpo or b"{}").get("dados", []) if st == 200 else []
            if not dados and st == 200:
                st, _, corpo = _get(f"{base}/portal/dados-abertos/diario-oficial/{ate.year - 1}")
                dados = json.loads(corpo or b"{}").get("dados", []) if st == 200 else []
            ultima = max((date.fromisoformat(d["data"][:10]) for d in dados
                          if isinstance(d, dict) and d.get("data")), default=None)
        except (ConnectionError, ValueError):
            pass
    return dict(itens=itens, url_modulo=url_mod, ultima=ultima)


# --------------------------------------------------------------------------- NucleoGov

def _candidatos_nucleogov(m: dict) -> list[str]:
    host = urllib.parse.urlparse(m["site"]).netloc.lower().removeprefix("www.")
    cands = []
    for l in json.loads(m.get("links_diario") or "[]"):
        h = urllib.parse.urlparse(l["url"]).netloc.lower()
        if h and h.removeprefix("www.") != host and h.endswith(".gov.br") and re.match(r"(www\.)?(dom|diario)", h):
            cands.append(h)
    cands += [f"dom.{host}", f"diariooficial.{host}", f"diario.{host}", f"diariomunicipal.{host}"]
    return list(dict.fromkeys(cands))


def nucleogov(m: dict, desde: date, ate: date) -> dict:
    api = None
    for h in _candidatos_nucleogov(m):
        try:
            st, _, corpo = _get(f"https://{h}/api/diarios/ultimoDiario", tentativas=1, timeout=20, aceita_404=True)
        except ConnectionError:
            continue
        if st == 200 and corpo[:1] in (b"[", b"{"):
            api = f"https://{h}/api"
            break
    if not api:
        raise SemModulo("nenhum subdomínio com a API de diário da NucleoGov")
    itens, ultima = [], None
    for pag in range(1, 200):
        st, _, corpo = _get(f"{api}/diarios?page={pag}")
        r = json.loads(corpo)
        if isinstance(r, list):  # versões antigas da API devolvem a lista sem paginação
            r = dict(data=r, last_page=1)
        dados = r.get("data", [])
        fim = False
        for d in dados:
            dt = date.fromisoformat(d["data"][:10]) if d.get("data") else None
            pdfs = [x for x in d.get("midias") or [] if (x.get("mime_type") or "").endswith("pdf")]
            if dt and pdfs and dt <= date.today():
                ultima = max(ultima or dt, dt)
            if dt and dt < desde:
                fim = True
                continue
            if not dt or dt > ate or not pdfs:
                continue
            tipo = ((d.get("tipo") or {}).get("descricao") or "")
            for x in pdfs:
                itens.append(dict(edicao=d.get("numero"), data=dt, extra="extra" in tipo.lower(), url=x["url"]))
        if fim or not dados or pag >= (r.get("last_page") or pag):
            break
    return dict(itens=itens, url_modulo=api.removesuffix("/api"), ultima=ultima)


# --------------------------------------------------------------------------- KingPage

def kingpage(m: dict, desde: date, ate: date) -> dict:
    base = _base(m["site"])
    url_mod = f"{base}/diario-oficial-eletronico"
    fmt = lambda d: d.strftime("%d/%m/%Y")  # noqa: E731

    def busca(d0: date, d1: date) -> list[dict]:
        st, _, corpo = _get(f"{url_mod}/diario/busca?data={fmt(d0)}&dataFinal={fmt(d1)}")
        s = _texto(corpo)
        if st != 200 or "frmBusca" not in s:
            raise SemModulo(f"HTTP {st}" if st != 200 else "sem formulário de busca do diário")
        s = re.sub(r"<script.*?</script>", " ", s, flags=re.S)
        out, vistos = [], set()
        for mt in re.finditer(r'href="(/diario-oficial-eletronico/download/(\d+))"', s):
            if mt.group(2) in vistos:
                continue
            vistos.add(mt.group(2))
            ctx = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s[max(0, mt.start() - 700):mt.start()]))
            ctx = ctx[max(0, ctx.rfind("Edição Nº") - 60):] if "Edição Nº" in ctx else ctx
            ed = re.search(r"Edição Nº ?(\S+)", ctx)
            out.append(dict(edicao=ed.group(1) if ed else None, data=_dmy(ctx.split("Publicado em:")[-1]),
                            extra="extra" in ctx.lower(), url=base + mt.group(1)))
        return out

    itens = []
    for d0, d1 in _janelas(desde, ate, 10):
        itens += busca(d0, d1)
    ultima = max((i["data"] for i in itens if i["data"]), default=None)
    if not ultima:
        antigos = busca(ate - timedelta(days=730), ate)
        ultima = max((i["data"] for i in antigos if i["data"]), default=None)
    return dict(itens=itens, url_modulo=url_mod, ultima=ultima)


# --------------------------------------------------------------------------- CR2 (WordPress)

RE_DIARIO = re.compile(r"di[aá]rio[\s_-]*oficial|diariooficial|\bdo[mae]\b|edi[cç][aã]o|\bed\.?\s*n?[º°o]?\s*\d", re.I)
RE_NAO = re.compile(r"di[aá]rias|decreto|lei\b|portaria|edital|contrato|balan[cç]o", re.I)


def _wp_media(base: str, termo: str, after: date | None, before: date | None) -> tuple[int, list[dict]]:
    q = dict(search=termo, mime_type="application/pdf", per_page=100, orderby="date", order="desc",
             _fields="id,date,title,source_url")
    if after:
        q["after"] = f"{after.isoformat()}T00:00:00"
    if before:
        q["before"] = f"{before.isoformat()}T23:59:59"
    out = []
    for pag in range(1, 30):
        st, _, corpo = _get(f"{base}/wp-json/wp/v2/media?{urllib.parse.urlencode(dict(q, page=pag))}",
                            aceita_404=True)
        if st != 200 or corpo[:1] != b"[":
            return st, out
        lote = json.loads(corpo)
        out += lote
        if len(lote) < 100 or not after:
            break
    return 200, out


SLUGS_CR2 = ("/diario-oficial/", "/diarios-oficiais/", "/diario-oficial-eletronico/", "/diario-oficial-do-municipio/",
             "/diario-eletronico/", "/portal/diarios-oficiais/")


def _cr2_paginas(m: dict, desde: date, ate: date) -> dict:
    """Plano B para os sites CR2 sem API de mídia útil: lê a página de diários do site
    (links de diário do mapa no mesmo domínio + slugs comuns) e pega os PDFs de diário."""
    raiz = _base(m["site"])
    host = urllib.parse.urlparse(raiz).netloc.removeprefix("www.")
    paginas = [l["url"] for l in json.loads(m.get("links_diario") or "[]")
               if urllib.parse.urlparse(l["url"]).netloc.removeprefix("www.") == host
               and not l["url"].lower().endswith(".pdf")]
    paginas = list(dict.fromkeys(paginas + [raiz + sl for sl in SLUGS_CR2]))
    for pg in paginas:
        try:
            st, final, corpo = _get(pg, tentativas=1)
        except ConnectionError:
            continue
        if st != 200:
            continue
        itens = {}
        for _ in range(12):  # segue a paginação do WordPress (/page/N/)
            s = _texto(corpo)
            for href in re.findall(r'href="([^"]+\.pdf)"', s, re.I):
                url = urllib.parse.urljoin(final, href)
                arq = urllib.parse.unquote(url.rsplit("/", 1)[-1])
                if not RE_DIARIO.search(arq) or RE_NAO.search(arq):
                    continue
                dt = _dmy(arq.replace("_", "-"))
                ed = re.search(r"(?:edi[cç][aã]o|\bed|oficial)[-_. ]*n?[º°o]?[-_. ]*(\d+)", arq, re.I)
                itens[url] = dict(edicao=ed.group(1) if ed else None, data=dt, extra="extra" in arq.lower(), url=url)
            datas = [i["data"] for i in itens.values() if i["data"]]
            prox = re.search(r'href="([^"]+/page/\d+/?)"[^>]*>\s*(?:Pr[oó]xim|&raquo;|»|Next)', s)
            if not prox or (datas and min(datas) < desde):
                break
            try:
                st, final, corpo = _get(urllib.parse.urljoin(final, prox.group(1)), tentativas=1)
            except ConnectionError:
                break
        com_data = [i for i in itens.values() if i["data"]]
        if com_data:
            return dict(itens=[i for i in com_data if desde <= i["data"] <= ate], url_modulo=pg,
                        ultima=max(i["data"] for i in com_data if i["data"] <= date.today()))
    raise SemModulo("WordPress sem PDFs de diário oficial (API de mídia e páginas de diário)")


def cr2(m: dict, desde: date, ate: date) -> dict:
    try:
        return _cr2_media(m, desde, ate)
    except SemModulo:
        return _cr2_paginas(m, desde, ate)


def _cr2_media(m: dict, desde: date, ate: date) -> dict:
    raiz = _base(m["site"])
    escolhido, brutos, ultimo_st = None, [], None
    for base in (raiz, raiz + "/portal"):
        st, lst = _wp_media(base, "diario", desde, ate)
        ultimo_st = st
        if st == 200:
            escolhido, brutos = base, lst
            _, lst2 = _wp_media(base, "diário", desde, ate)
            brutos += lst2
            break
    if not escolhido:
        raise SemModulo(f"sem API REST do WordPress (HTTP {ultimo_st})")

    def converte(x: dict) -> dict | None:
        titulo = html.unescape((x.get("title") or {}).get("rendered") or "")
        arq = urllib.parse.unquote(x["source_url"].rsplit("/", 1)[-1])
        alvo = f"{titulo} {arq}"
        if not RE_DIARIO.search(alvo) or RE_NAO.search(alvo):
            return None
        dt = _dmy(alvo)
        up = re.search(r"/uploads/(\d{4})/(\d{2})/", x["source_url"])
        if not dt:
            dt = date.fromisoformat(x["date"][:10])
            # arquivo antigo reenviado agora (pasta de upload de meses atrás): a data de upload engana
            if up and date(int(up.group(1)), int(up.group(2)), 1) < dt.replace(day=1) - timedelta(days=40):
                return None
        ed = re.search(r"(?:edi[cç][aã]o|\bed|n[º°o])\.?\s*n?[º°o]?\s*(\d+)", alvo, re.I)
        return dict(edicao=ed.group(1) if ed else None, data=dt, extra="extra" in alvo.lower(),
                    url=x["source_url"])

    # o mesmo diário reenviado vira "arquivo-1.pdf": fica um por (edição, extra, data)
    itens = {}
    for i in sorted(filter(None, map(converte, brutos)), key=lambda i: i["url"]):
        itens.setdefault((i["edicao"], i["extra"], i["data"]) if i["edicao"] else i["url"], i)
    itens = [i for i in itens.values() if desde <= i["data"] <= ate]
    ultima = max((i["data"] for i in itens), default=None)
    if not ultima:
        _, recentes = _wp_media(escolhido, "diario", None, None)
        ultima = max((i["data"] for i in map(converte, recentes) if i), default=None)
        if ultima is None:
            raise SemModulo("WordPress sem PDFs de diário oficial na biblioteca de mídia")
    return dict(itens=itens, url_modulo=f"{escolhido}/wp-json/wp/v2/media", ultima=ultima)


COLETORES = {"Instar": ("instar", instar), "NucleoGov": ("nucleogov", nucleogov),
             "KingPage": ("kingpage", kingpage), "CR2": ("cr2", cr2)}


# --------------------------------------------------------------------------- destino do diário

def destino(m: dict) -> str | None:
    """Onde o mapa diz que o diário está, quando não é no módulo do fornecedor."""
    hosts = [urllib.parse.urlparse(l["url"]).netloc.lower() for l in json.loads(m.get("links_diario") or "[]")]
    regras = [("diariomunicipal.com.br", "SIGPub"), ("imprensaoficialmunicipal.com.br", "Imprensa Oficial Municipal"),
              ("diariooficialms.com.br", "Assomasul (MS)"), ("dio.es.gov.br", "DIO-ES"),
              ("diarioficialdosmunicipios.org", "diarioficialdosmunicipios.org"), ("indap.org.br", "INDAP"),
              ("imprensaoficial.org", "imprensaoficial.org"), ("govbrdioenet.com.br", "DIOENET"),
              ("femurn.org.br", "FEMURN"), ("imap.org.br", "IMAP"), ("docgedsistemas", "DocGED")]
    for h in hosts:
        for pad, nome in regras:
            if pad in h:
                return nome
    return "outro site" if hosts else None


# --------------------------------------------------------------------------- fila

def nome_arquivo(fonte: str, tid: str, data: date | None, url: str) -> str:
    h = hashlib.sha1(url.encode()).hexdigest()[:10]
    return f"{fonte}_{tid}_{data or 'sem-data'}_{h}.pdf"


def enfileira(con, fonte: str, m: dict, itens: list[dict]) -> int:
    novos = 0
    for it in itens:
        it["url"] = urllib.parse.quote(it["url"], safe=":/?&=%#+,;@~!$'()*[]")  # acentos no nome do arquivo
        # mesma (município, data) já veio por outra fonte (ex.: Querido Diário): não duplica
        if it["data"] and con.execute(
                "SELECT 1 FROM edicoes WHERE territory_id=%s AND data_publicacao=%s AND fonte<>%s LIMIT 1",
                (m["cod_ibge"], it["data"], fonte)).fetchone():
            continue
        cur = con.execute(
            """INSERT INTO edicoes (fonte, url, territory_id, uf, municipio, data_publicacao, edicao, ind_extra, arquivo)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (fonte, it["url"], m["cod_ibge"], m["uf"], m["municipio"], it["data"], it.get("edicao"),
             int(bool(it.get("extra"))), nome_arquivo(fonte, m["cod_ibge"], it["data"], it["url"])))
        novos += cur.rowcount
    return novos


def registra(con, fonte: str, m: dict, status: str, **kw) -> None:
    con.execute(
        """INSERT INTO fontes_municipio (fonte, territory_id, municipio, uf, status, destino, detalhe, url_modulo,
                                         ultima_publicacao, edicoes_janela, novas)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (fonte, territory_id) DO UPDATE SET status=EXCLUDED.status, destino=EXCLUDED.destino,
             detalhe=EXCLUDED.detalhe, url_modulo=EXCLUDED.url_modulo,
             ultima_publicacao=COALESCE(EXCLUDED.ultima_publicacao, fontes_municipio.ultima_publicacao),
             edicoes_janela=EXCLUDED.edicoes_janela, novas=EXCLUDED.novas, verificado_em=now()""",
        (fonte, m["cod_ibge"], m["municipio"], m["uf"], status, kw.get("destino"), kw.get("detalhe"),
         kw.get("url_modulo"), kw.get("ultima"), kw.get("n"), kw.get("novas")))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mapa", type=Path, default=MAPA)
    ap.add_argument("--fornecedor", action="append", choices=list(COLETORES), help="padrão: os quatro")
    ap.add_argument("--desde", default=(date.today() - timedelta(days=30)).isoformat())
    ap.add_argument("--ate", default=date.today().isoformat())
    ap.add_argument("--sobreposicao", type=int, default=3)
    ap.add_argument("--threads", type=int, default=12)
    ap.add_argument("--limite", type=int, default=0, help="máximo de municípios por fornecedor")
    ap.add_argument("--incluir-qd", action="store_true", help="consulta também municípios já cobertos pelo QD")
    args = ap.parse_args()

    db.cria_esquema()
    with db.conecta(autocommit=True) as con:
        con.execute(DDL)
    forns = args.fornecedor or list(COLETORES)
    with open(args.mapa, encoding="utf-8") as f:
        muns = [r for r in csv.DictReader(f) if r["fornecedor_site"] in forns]
    if args.limite:
        por = {}
        muns = [r for r in muns if por.setdefault(r["fornecedor_site"], []).append(r) or
                len(por[r["fornecedor_site"]]) <= args.limite]
    desde0, ate = date.fromisoformat(args.desde), date.fromisoformat(args.ate)

    with db.conecta() as con:
        ex = db.abre_execucao(con, "fornecedores", {k: str(v) for k, v in vars(args).items()})
        qd = {r["territory_id"] for r in con.execute(
            "SELECT DISTINCT territory_id FROM edicoes WHERE fonte='querido_diario'")}
        cursores = {(r["fonte"], r["territory_id"]): r["ate"] for r in con.execute("SELECT * FROM cursores")}
        con.commit()

    def tarefa(m: dict):
        fonte, fn = COLETORES[m["fornecedor_site"]]
        if m["cod_ibge"] in qd and not args.incluir_qd:
            return m, fonte, "coberto_qd", None, 0.0
        cur = cursores.get((fonte, m["cod_ibge"]))
        desde = max(desde0, cur - timedelta(days=args.sobreposicao)) if cur else desde0
        t0 = time.time()
        try:
            r = fn(m, desde, ate)
            if not r["itens"] and not r["ultima"]:
                return m, fonte, "sem_modulo", f"módulo existe mas sem edições publicadas ({r['url_modulo']})", \
                    time.time() - t0
            return m, fonte, "ok", r, time.time() - t0
        except SemModulo as e:
            return m, fonte, "sem_modulo", str(e), time.time() - t0
        except Exception as e:  # noqa: BLE001  (um site quebrado não pode parar a rodada)
            return m, fonte, "erro", f"{type(e).__name__}: {e}"[:300], time.time() - t0

    tot: dict = {}
    with ThreadPoolExecutor(args.threads) as pool, db.conecta() as con:
        for fut in as_completed([pool.submit(tarefa, m) for m in muns]):
            m, fonte, status, r, seg = fut.result()
            t = tot.setdefault(fonte, dict(municipios=0, ok=0, sem_modulo=0, erro=0, coberto_qd=0,
                                           edicoes=0, novas=0))
            t["municipios"] += 1
            t[status] += 1
            if status == "ok":
                n = enfileira(con, fonte, m, r["itens"])
                registra(con, fonte, m, "ok", url_modulo=r["url_modulo"], ultima=r["ultima"],
                         n=len(r["itens"]), novas=n)
                con.execute("""INSERT INTO cursores (fonte, territory_id, ate) VALUES (%s,%s,%s)
                               ON CONFLICT (fonte, territory_id) DO UPDATE SET ate=EXCLUDED.ate, atualizado_em=now()""",
                            (fonte, m["cod_ibge"], ate))
                t["edicoes"] += len(r["itens"])
                t["novas"] += n
                msg = f"{len(r['itens'])} edições, {n} novas, última {r['ultima']}"
            else:
                registra(con, fonte, m, status, detalhe=r, destino=destino(m))
                msg = r or ""
            con.commit()
            print(f"{fonte:9} {m['cod_ibge']} {m['municipio'][:24]:24} {m['uf']} {status:10} {seg:5.1f}s {msg}",
                  flush=True)
        db.fecha_execucao(con, ex, tot)
        con.commit()
    print(json.dumps(tot, indent=1))


if __name__ == "__main__":
    main()
