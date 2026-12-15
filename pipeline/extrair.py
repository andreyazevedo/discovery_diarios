"""Etapa 1: PDF -> linhas ordenadas e limpas (data/int/<diario>/).

Para cada página:
  1. extrai linhas com posição, fonte e negrito (PyMuPDF);
  2. usa OCR (Tesseract) quando a página não tem camada de texto útil;
  3. detecta colunas e reconstrói a ordem de leitura (faixas horizontais
     separadas por linhas de largura total; dentro de cada faixa, coluna a coluna);
  4. junta pedaços de uma mesma linha visual (células de tabela viram "a | b");
  5. remove cabeçalho/rodapé repetidos entre páginas.

Saída: paginas.jsonl (uma página por linha, com as linhas e seus atributos) e meta.json.
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

import pymupdf

TESSDATA = next((p for p in (os.environ.get("TESSDATA_PREFIX", ""),
                             "/usr/share/tesseract-ocr/5/tessdata",
                             "/usr/share/tesseract-ocr/4.00/tessdata",
                             "/usr/share/tessdata",
                             "/opt/homebrew/share/tessdata",  # macOS (Homebrew, Apple Silicon)
                             "/usr/local/share/tessdata")     # macOS (Homebrew, Intel)
                 if p and os.path.isdir(p)), None)


@dataclass
class Linha:
    texto: str
    x0: float
    y0: float
    x1: float
    y1: float
    tam: float
    negrito: bool
    pagina: int  # 1-based
    col: int = 0          # índice da coluna na faixa
    col_x0: float = 0.0   # limites da coluna (para medir centralização)
    col_x1: float = 0.0
    gap_antes: float = 0.0  # espaço vertical em relação à linha anterior na mesma coluna

    @property
    def centralizada(self) -> bool:
        larg_col = max(self.col_x1 - self.col_x0, 1)
        larg = self.x1 - self.x0
        if larg > 0.92 * larg_col:
            return False
        c_col = (self.col_x0 + self.col_x1) / 2
        c = (self.x0 + self.x1) / 2
        return abs(c - c_col) < 0.06 * larg_col and (self.x0 - self.col_x0) > 0.04 * larg_col


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\d+", "0", s)
    s = re.sub(r"[|•·\-–—_]+", " ", s)
    return re.sub(r"\s+", " ", s).strip(" 0") or "0"


def _limpa(s: str) -> str:
    s = s.replace("­", "").replace("ﬁ", "fi").replace("ﬂ", "fl")
    s = re.sub(r"[\t  ]+", " ", s)
    return s.strip()


# ---------------------------------------------------------------- extração bruta

RE_FONTE_GENERICA = re.compile(r"(?:[A-Z]{6}\+|CIDFont\+)?[A-Z]{0,2}\d+")
RE_FONTE_NEGRITO = re.compile(r"bold|black|heavy|,bd|-bd", re.I)


def _tinta(page: pymupdf.Page, spans: list[dict]) -> float:
    """Fração de pixels escuros nos maiores trechos desenhados com uma fonte."""
    dens = []
    for s in sorted(spans, key=lambda s: -len(s["text"]))[:3]:
        pm = page.get_pixmap(clip=pymupdf.Rect(s["bbox"]), matrix=pymupdf.Matrix(4, 4),
                             colorspace=pymupdf.csGRAY)
        amostra = pm.samples
        if amostra:
            dens.append(sum(1 for x in amostra if x < 128) / len(amostra))
    return sorted(dens)[len(dens) // 2] if dens else 0.0


def _fontes_negrito_por_tinta(page: pymupdf.Page, d: dict) -> set[str]:
    """Fontes com nome genérico ("CIDFont+F3") não dizem se são negrito, e a flag do PDF
    também falta. Compara a tinta de cada uma com a da fonte dominante da página."""
    por_fonte: dict[str, list[dict]] = {}
    for b in d["blocks"]:
        for l in b.get("lines", []):
            for s in l["spans"]:
                if len(s["text"].strip()) >= 6:
                    por_fonte.setdefault(s["font"], []).append(s)
    genericas = [f for f in por_fonte if RE_FONTE_GENERICA.fullmatch(f)]
    if not genericas:
        return set()
    dominante = max(por_fonte, key=lambda f: sum(len(s["text"]) for s in por_fonte[f]))
    if RE_FONTE_NEGRITO.search(dominante):
        return set()
    ref = _tinta(page, por_fonte[dominante])
    if ref <= 0:
        return set()
    return {f for f in genericas if f != dominante
            and abs(por_fonte[f][0]["size"] - por_fonte[dominante][0]["size"]) < 1.5
            and _tinta(page, por_fonte[f]) >= 1.25 * ref}


def _linhas_pagina(page: pymupdf.Page, pno: int, ocr: bool) -> tuple[list[Linha], bool]:
    tp = None
    usou_ocr = False
    if ocr:
        txt = page.get_text("text").strip()
        area_img = sum((b["bbox"][2] - b["bbox"][0]) * (b["bbox"][3] - b["bbox"][1])
                       for b in page.get_text("dict")["blocks"] if b["type"] == 1)
        area_pag = page.rect.width * page.rect.height
        # página escaneada: pouco texto e imagem grande (o pouco texto costuma ser só o
        # cabeçalho/rodapé que o sistema do diário sobrepôs à imagem)
        escaneada = ((len(txt) < 200 and area_img > 0.3 * area_pag)
                     or (len(txt) < 500 and area_img > 0.5 * area_pag))
        if escaneada and TESSDATA:
            try:
                tp = page.get_textpage_ocr(language="por", dpi=200, full=True, tessdata=TESSDATA)
                usou_ocr = True
                if len(txt) >= 200 and len(page.get_text("text", textpage=tp)) < max(600, 2 * len(txt)):
                    # OCR não trouxe texto novo (ex.: página de propaganda): fica o texto nativo
                    tp, usou_ocr = None, False
            except Exception:  # noqa: BLE001
                tp = None
    d = page.get_text("dict", textpage=tp) if tp else page.get_text("dict")
    negrito_tinta = set() if tp else _fontes_negrito_por_tinta(page, d)
    out = []
    vistos = set()  # PDFs que "simulam negrito" desenhando o texto duas vezes
    for b in d["blocks"]:
        if b["type"] != 0:
            continue
        for l in b["lines"]:
            if abs(l["dir"][1]) > 0.2:  # texto vertical (carimbos laterais de assinatura)
                continue
            spans = [s for s in l["spans"] if s["text"].strip()]
            if not spans:
                continue
            t = _limpa("".join(s["text"] for s in l["spans"]))
            if not t:
                continue
            chars = sum(len(s["text"].strip()) for s in spans)
            neg = sum(len(s["text"].strip()) for s in spans
                      if (s["flags"] & 16) or RE_FONTE_NEGRITO.search(s["font"]) or s["font"] in negrito_tinta)
            x0 = min(s["bbox"][0] for s in spans); x1 = max(s["bbox"][2] for s in spans)
            y0 = min(s["bbox"][1] for s in spans); y1 = max(s["bbox"][3] for s in spans)
            chave = (t, round(x0 / 3), round(y0 / 3))
            if chave in vistos:
                continue
            vistos.add(chave)
            out.append(Linha(t, x0, y0, x1, y1, max(s["size"] for s in spans),
                             neg > 0.6 * chars, pno + 1))
    return out, usou_ocr


# ---------------------------------------------------------------- colunas

def _melhor_divisor(linhas: list[Linha], xa: float, xb: float) -> float | None:
    """Procura uma calha vertical entre xa e xb.

    Critério: dos dois lados da calha precisa haver linhas "longas" (>= 55% da largura do
    lado), típicas de texto corrido em coluna; isso evita confundir células de tabela ou
    assinaturas alinhadas à direita com colunas. Linhas que cruzam a calha são permitidas
    (títulos/tabelas de largura total) e viram faixas separadas em `_ordena`.
    """
    if len(linhas) < 6:
        return None
    larg = xb - xa
    melhor, melhor_x = None, None
    for i in range(30, 71):
        x = xa + larg * i / 100
        esq = [l for l in linhas if l.x1 <= x + 1]
        dir_ = [l for l in linhas if l.x0 >= x - 1]
        if len(esq) < 3 or len(dir_) < 3:
            continue
        lx0 = min(l.x0 for l in esq); rx1 = max(l.x1 for l in dir_)
        longas_e = sum(1 for l in esq if l.x1 - l.x0 >= 0.55 * (x - lx0))
        longas_d = sum(1 for l in dir_ if l.x1 - l.x0 >= 0.55 * (rx1 - x))
        cruza = len(linhas) - len(esq) - len(dir_)
        if (longas_e < 4 or longas_d < 4) and cruza <= 0.03 * len(linhas):
            # 3+ colunas de mesma largura: o lado "largo" contém outra calha, então suas
            # linhas são curtas em relação a ele. Compara com a largura típica do outro lado.
            def p90(ls):
                ws = sorted(l.x1 - l.x0 for l in ls)
                return ws[int(0.9 * (len(ws) - 1))]
            if longas_e >= 8 and len(dir_) >= 0.25 * len(linhas):
                ref = min(rx1 - x, 1.1 * p90(esq))
                longas_d = sum(1 for l in dir_ if l.x1 - l.x0 >= 0.55 * ref)
            elif longas_d >= 8 and len(esq) >= 0.25 * len(linhas):
                ref = min(x - lx0, 1.1 * p90(dir_))
                longas_e = sum(1 for l in esq if l.x1 - l.x0 >= 0.55 * ref)
            if longas_e < 8 or longas_d < 8:
                continue
        elif longas_e < 4 or longas_d < 4:
            continue
        frac_longas = (longas_e + longas_d) / len(linhas)
        if frac_longas < 0.25:
            continue
        score = cruza / len(linhas) - frac_longas + abs(i - 50) / 500
        if melhor is None or score < melhor:
            melhor, melhor_x = score, x
    return melhor_x


def _divisor_prior(linhas: list[Linha], x: float) -> float | None:
    """Testa a calha mais comum do documento numa página em que a detecção falhou
    (ex.: coluna de texto ao lado de coluna com tabela)."""
    if len(linhas) < 6:
        return None
    cruza = sum(1 for l in linhas if l.x0 < x - 1 and l.x1 > x + 1)
    esq = sum(1 for l in linhas if l.x1 <= x + 1)
    dir_ = sum(1 for l in linhas if l.x0 >= x - 1)
    if cruza < 0.3 * len(linhas) and esq >= 3 and dir_ >= 3:
        return x
    return None


def _ordena(linhas: list[Linha], xa: float, xb: float, prof: int = 0,
            prior: float | None = None) -> list[Linha]:
    """Ordem de leitura: XY-cut simplificado (até 3 níveis de colunas)."""
    linhas = sorted(linhas, key=lambda l: (round(l.y0, 0), l.x0))
    div = _melhor_divisor(linhas, xa, xb) if prof < 3 else None
    if div is None and prior is not None and prof == 0:
        div = _divisor_prior(linhas, prior)
    if div is None:
        # limites da coluna = extensão real do texto (para medir centralização)
        cx0 = min((l.x0 for l in linhas), default=xa) if len(linhas) >= 3 else xa
        cx1 = max((l.x1 for l in linhas), default=xb) if len(linhas) >= 3 else xb
        for l in linhas:
            l.col_x0, l.col_x1 = cx0, cx1
        return linhas
    # faixas: linhas que atravessam a calha quebram a página em blocos verticais
    out: list[Linha] = []
    bloco: list[Linha] = []

    def fecha():
        if not bloco:
            return
        esq = [l for l in bloco if l.x1 <= div + 1]
        dir_ = [l for l in bloco if l.x0 >= div - 1]
        out.extend(_ordena(esq, xa, div, prof + 1))
        out.extend(_ordena(dir_, div, xb, prof + 1))
        bloco.clear()

    for l in linhas:
        if l.x0 < div - 1 and l.x1 > div + 1:
            fecha()
            l.col_x0 = min(x.x0 for x in linhas); l.col_x1 = max(x.x1 for x in linhas)
            out.append(l)
        else:
            bloco.append(l)
    fecha()
    return out


def _fios_verticais(page: pymupdf.Page) -> list[tuple[float, float, float]]:
    """Fios verticais desenhados entre colunas (x, y0, y1): finos e altos."""
    fios = []
    for dr in page.get_drawings():
        r = dr["rect"]
        if r.width <= 2.5 and r.height >= 80:
            fios.append(((r.x0 + r.x1) / 2, r.y0, r.y1))
    return fios


def _numerica(t: str) -> bool:
    s = re.sub(r"\s", "", t)
    return bool(s) and sum(c.isdigit() or c in ".,-()%|R$" for c in s) > 0.6 * len(s)


def _ordena_por_fios(linhas: list[Linha], fios: list[tuple[float, float, float]], w: float,
                     prior: float | None) -> list[Linha] | None:
    """Páginas que desenham fios entre colunas (DOM São Paulo): o fio diz onde está a calha e
    até onde vai a zona em colunas. Entre zonas de colunas pode haver texto de largura
    total, ordenado pela heurística geral. Devolve None se os fios não parecem de colunas."""
    if not fios or not linhas:
        return None
    # agrupa fios com faixa vertical sobreposta numa mesma zona de colunas
    zonas: list[list] = []
    for x, y0, y1 in sorted(fios, key=lambda f: f[1]):
        for z in zonas:
            if y0 <= z[1] + 5 and y1 >= z[0] - 5:
                z[0], z[1] = min(z[0], y0), max(z[1], y1)
                z[2].append(x)
                break
        else:
            zonas.append([y0, y1, [x]])
    validas = []
    for y0, y1, xs in zonas:
        xs = sorted({round(x) for x in xs})
        bordas = [0.0] + xs + [w]
        larguras = [b - a for a, b in zip(bordas, bordas[1:])]
        # fios de coluna: 2 a 4 colunas largas; mais que isso é tabela
        if not (1 <= len(xs) <= 3 and min(larguras) >= 0.18 * w):
            continue
        # o título da coluna costuma ficar logo acima do topo do fio
        validas.append((y0 - 20, y1 + 4, xs))
    if not validas:
        return None
    validas.sort()
    out: list[Linha] = []
    resto: list[Linha] = []
    cy = lambda l: (l.y0 + l.y1) / 2  # noqa: E731
    cursor = -1e9
    for y0, y1, xs in validas:
        livres = [l for l in linhas if cursor <= cy(l) < y0]
        if livres:
            out.extend(_ordena(livres, 0, w, prior=prior))
        zona = [l for l in linhas if y0 <= cy(l) < y1]
        bordas = [0.0] + xs + [w]
        colunas: list[list[Linha]] = [[] for _ in range(len(bordas) - 1)]
        largas: list[Linha] = []
        for l in zona:
            cx = (l.x0 + l.x1) / 2
            i = sum(1 for x in xs if x < cx)
            # linha que atravessa o fio de verdade (mais que uns poucos pontos) é de largura total
            if any(l.x0 < x - 8 and l.x1 > x + 8 for x in xs) and (l.x1 - l.x0) > 1.3 * (bordas[i + 1] - bordas[i]):
                largas.append(l)
            else:
                colunas[i].append(l)
        if largas and len(largas) > 0.2 * len(zona):
            return None
        # fio de borda de tabela (rótulo | valores): uma "coluna" só de números não é coluna de texto
        for col in colunas:
            if len(col) >= 4 and sum(_numerica(l.texto) for l in col) > 0.5 * len(col):
                return None
        for i, col in enumerate(colunas):
            col.sort(key=lambda l: (round(l.y0), l.x0))
            if len(col) >= 3:
                cx0, cx1 = min(l.x0 for l in col), max(l.x1 for l in col)
            else:
                cx0, cx1 = bordas[i], bordas[i + 1]
            for l in col:
                l.col_x0, l.col_x1 = cx0, cx1
            out.extend(col)
        for l in largas:
            l.col_x0, l.col_x1 = 0, w
        out.extend(sorted(largas, key=lambda l: l.y0))
        cursor = y1
    livres = [l for l in linhas if cy(l) >= cursor]
    if livres:
        out.extend(_ordena(livres, 0, w, prior=prior))
    return out


def _junta_mesma_linha(linhas: list[Linha]) -> list[Linha]:
    """Une fragmentos na mesma altura e mesma coluna (palavras soltas, células de tabela)."""
    out: list[Linha] = []
    for l in linhas:
        if out:
            p = out[-1]
            mesma_col = (p.col_x0, p.col_x1) == (l.col_x0, l.col_x1)
            sobrepoe = min(p.y1, l.y1) - max(p.y0, l.y0) > 0.5 * min(p.y1 - p.y0, l.y1 - l.y0)
            if mesma_col and sobrepoe and l.x0 >= p.x1 - 2:
                sep = " " if l.x0 - p.x1 < 1.5 * max(p.tam, 1) else " | "
                p.texto = f"{p.texto}{sep}{l.texto}"
                p.x1 = max(p.x1, l.x1); p.y1 = max(p.y1, l.y1)
                p.negrito = p.negrito and l.negrito
                continue
        out.append(l)
    return out


RE_TAG = re.compile(r"(<#E\.G\.B#[\d#]+/?>)")


def _separa_tags(linhas: list[Linha]) -> list[Linha]:
    """Marcadores de sistema colados ao texto (ex.: "Prefeito<#E.G.B#256300#1#259845/>")
    viram linhas próprias, para servirem de delimitador."""
    out = []
    for l in linhas:
        if "<#E.G.B#" not in l.texto:
            out.append(l)
            continue
        for parte in RE_TAG.split(l.texto):
            if parte.strip():
                out.append(Linha(**{**asdict(l), "texto": parte.strip()}))
    return out


def _gaps(linhas: list[Linha]) -> None:
    ant = None
    for l in linhas:
        if ant is not None and (ant.col_x0, ant.col_x1) == (l.col_x0, l.col_x1) and l.y0 >= ant.y0:
            l.gap_antes = l.y0 - ant.y1
        else:
            l.gap_antes = 99.0
        ant = l


# ---------------------------------------------------------------- cabeçalho/rodapé

PADROES_MARGEM = re.compile(
    r"(assinad[oa] digitalmente|certifica[cç][aã]o digital|c[oó]digo de verifica|"
    r"autenticidade|verifica(r|cao|ção) .*(https?|www)|^p[aá]gina \d+|^\d{1,4}$|"
    r"^p[aá]g\.? \d+|icp-brasil|medida provis[oó]ria n?º? ?2\.200|^_{10,}$)", re.I)


# Delimitadores estruturais de publicação nunca são tratados como cabeçalho/rodapé.
PROTEGIDAS = re.compile(r"^(<#E\.G\.B#|Publica[cç][aã]o N[º°o]\s*\d+\s*[-–])", re.I)


def remove_cab_rod(paginas: list[list[Linha]], alturas: list[float]) -> tuple[list[list[Linha]], dict]:
    n = len(paginas)

    def margem(linhas: list[Linha], h: float) -> set[int]:
        """Índices candidatos a cabeçalho/rodapé: as 8 linhas mais altas e as 6 mais baixas
        da página, desde que no terço superior/inferior."""
        ordem = sorted(range(len(linhas)), key=lambda i: linhas[i].y0)
        topo = [i for i in ordem[:8] if linhas[i].y1 < 0.3 * h]
        base = [i for i in ordem[-6:] if linhas[i].y0 > 0.7 * h]
        return set(topo + base)

    cont = Counter()
    for linhas, h in zip(paginas, alturas):
        cont.update({_norm(linhas[i].texto) for i in margem(linhas, h)})
    lim = max(2, 0.4 * n)
    repetidos = {k for k, v in cont.items() if v >= lim and len(k) > 1}
    removidas = Counter()
    out = []
    for linhas, h in zip(paginas, alturas):
        ficam = []
        cand = margem(linhas, h)
        for i, l in enumerate(linhas):
            na_margem = i in cand
            k = _norm(l.texto)
            if na_margem and not PROTEGIDAS.match(l.texto) and (k in repetidos or (n > 1 and PADROES_MARGEM.search(l.texto))):
                removidas[k] += 1
                continue
            ficam.append(l)
        out.append(ficam)
    return out, {"padroes_removidos": [k for k, _ in removidas.most_common(15)],
                 "linhas_removidas": sum(removidas.values())}


# ---------------------------------------------------------------- driver

def extrai_pdf(caminho: Path, saida_dir: Path, meta_extra: dict | None = None, ocr: bool = True) -> dict:
    doc = pymupdf.open(caminho)
    paginas, alturas, ncols, ocr_pags = [], [], [], []
    brutas = []
    for pno, page in enumerate(doc):
        linhas, usou_ocr = _linhas_pagina(page, pno, ocr)
        if usou_ocr:
            ocr_pags.append(pno + 1)
        brutas.append(linhas)
    # 1ª passada: calha mais frequente do documento (prior para páginas ambíguas)
    calhas = []
    for pno, linhas in enumerate(brutas):
        x = _melhor_divisor(linhas, 0, doc[pno].rect.width)
        if x is not None:
            calhas.append(x)
    prior = None
    if calhas:
        viz = [(sum(1 for y in calhas if abs(y - x) <= 15), x) for x in calhas]
        n, _ = max(viz)
        if n >= 0.4 * len(brutas):
            prox = sorted(y for c, y in viz if c == n)
            prior = prox[len(prox) // 2]
    for pno, linhas in enumerate(brutas):
        page = doc[pno]
        w = page.rect.width
        ordenadas = _ordena_por_fios(linhas, _fios_verticais(page), w, prior)
        if ordenadas is None:
            ordenadas = _ordena(linhas, 0, w, prior=prior)
        ordenadas = _separa_tags(_junta_mesma_linha(ordenadas))
        ncols.append(len({(l.col_x0, l.col_x1) for l in ordenadas if l.col_x1 - l.col_x0 < 0.7 * w}) or 1)
        paginas.append(ordenadas)
        alturas.append(page.rect.height)
    paginas, info_cr = remove_cab_rod(paginas, alturas)
    for linhas in paginas:
        _gaps(linhas)

    saida_dir.mkdir(parents=True, exist_ok=True)
    with open(saida_dir / "paginas.jsonl", "w", encoding="utf-8") as f:
        for i, linhas in enumerate(paginas, 1):
            f.write(json.dumps({"pagina": i,
                                "texto": "\n".join(l.texto for l in linhas),
                                "linhas": [asdict(l) for l in linhas]}, ensure_ascii=False) + "\n")
    toc = doc.get_toc()
    meta = {
        "arquivo_original": caminho.name,
        "caminho": str(caminho),
        "n_paginas": doc.page_count,
        "produtor": doc.metadata.get("producer"),
        "paginas_multicoluna": sum(1 for c in ncols if c > 1),
        "paginas_ocr": ocr_pags,
        "n_bookmarks": len(toc),
        "toc": toc,
        "cabecalho_rodape": info_cr,
        **(meta_extra or {}),
    }
    (saida_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return meta


def carrega(saida_dir: Path) -> tuple[dict, list[Linha]]:
    meta = json.loads((saida_dir / "meta.json").read_text(encoding="utf-8"))
    linhas = []
    with open(saida_dir / "paginas.jsonl", encoding="utf-8") as f:
        for ln in f:
            for d in json.loads(ln)["linhas"]:
                linhas.append(Linha(**d))
    return meta, linhas
