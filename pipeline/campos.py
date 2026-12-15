"""Extração de campos de um ato já segmentado: tipo, número, data, ementa, assinantes."""

from __future__ import annotations

import re
import unicodedata

MESES = {"janeiro": 1, "fevereiro": 2, "marco": 3, "março": 3, "abril": 4, "maio": 5, "junho": 6,
         "julho": 7, "agosto": 8, "setembro": 9, "outubro": 10, "novembro": 11, "dezembro": 12}


def sem_acento(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()


# Ordem importa: o primeiro padrão que casar com o título define o tipo.
# (regex aplicada ao título sem acento e em minúsculas)
TIPOS: list[tuple[str, str]] = [
    (r"\berrata\b|\bretifica", "errata"),
    (r"republica", "errata"),
    (r"portaria conjunta", "portaria_conjunta"),
    (r"medida provisoria", "medida_provisoria"),
    (r"decreto legislativo", "decreto_legislativo"),
    (r"^(lei|projeto de lei)\b|\blei (complementar|ordinaria|municipal) n", "lei"),
    (r"\bdecreto\b", "decreto"),
    (r"instrucao normativa", "instrucao_normativa"),
    (r"\bportaria\b", "portaria"),
    (r"\bresolucao\b", "resolucao"),
    (r"suspens\w* .*(licita|pregao|certame|concorrencia|dispensa)|(licita|pregao|certame).*suspens", "aviso_suspensao_licitacao"),
    (r"(extrato|resumo).*(aditivo|aditamento)|termo aditivo|\baditivo\b", "extrato_termo_aditivo"),
    (r"apostilamento", "extrato_termo_apostilamento"),
    (r"rescis|distrato", "extrato_termo_rescisao"),
    (r"termo de fomento", "extrato_termo_fomento"),
    (r"termo de colaboracao", "extrato_termo_colaboracao"),
    (r"convenio", "extrato_convenio"),
    (r"acordo de cooperacao", "acordo_cooperacao_tecnica"),
    (r"ata de registro de prec|\barp\b", "extrato_ata_registro_precos"),
    (r"homologa.*(licita|pregao|concorrencia|dispensa|certame|adjudica)|adjudica|resultado.*(licita|pregao|julgamento)|^homologacao$|termo de homologacao", "homologacao_licitacao"),
    (r"homologa.*concurso|homologa.*(processo seletivo|selecao)", "homologacao_concurso"),
    (r"(convoca|chamamento).*(concurso|processo seletivo|aprovad|classificad|selecao)", "convocacao_concurso"),
    (r"(resultado|classifica).*(concurso|processo seletivo|selecao)", "resultado_concurso_publico"),
    (r"ratifica|(dispensa|inexigibilidade|contratacao direta)", "aviso_licitacao"),
    (r"aviso.*(licita|pregao|concorrencia|tomada|cotacao|leilao|chamamento|credenciamento)|^(pregao|concorrencia|tomada de precos|leilao|chamada publica)", "aviso_licitacao"),
    (r"edital.*(licita|pregao|concorrencia|credenciamento|chamamento)", "edital_licitacao"),
    (r"edital.*citacao", "edital_citacao"),
    (r"edital.*(intima|notifica)|notificacao|intimacao", "edital_intimacao"),
    (r"(extrato|resumo).*contrato|^contrato\b|extrato\b", "extrato_contrato"),
    (r"licenca ambiental|licenca (previa|de instalacao|de operacao)", "extrato_licenca_ambiental"),
    (r"embargo|interdi", "embargo"),
    (r"consulta publica|audiencia publica", "consulta_publica"),
    (r"credito (suplementar|adicional|especial)", "credito_suplementar"),
    # rótulos do DOM São Paulo ("Súmula | Documento:", "Comunique-se | Documento:" ...)
    (r"^sumula\b|\b(in)?deferid[oa]\b", "despacho"),
    (r"comunique-se", "comunicado"),
    (r"^autorizacao\b", "autorizacao"),
    (r"^licenca\b|licenca (medica|premio|gestante|nojo|gala)", "concessao_licenca"),
    (r"auto de infracao|penalidade|^multa\b", "penalidade"),
    (r"^ferias\b", "concessao_ferias"),
    (r"^aposentadoria\b", "aposentadoria"),
    (r"promocao|progressao", "progressao_funcional"),
    (r"movimentacao de pessoal|^substituicao\b", "designacao"),
    (r"edital|convoca", "convocacao"),
    (r"comunicado|comunica", "comunicado"),
    (r"\bata\b", "ata"),
    (r"despacho", "despacho"),
    (r"decisao", "decisao"),
    (r"\bato\b", "ato_normativo_generico"),
    (r"\baviso\b", "aviso"),
    (r"balancete|balanco|relatorio (resumido|de gestao)|rreo|rgf|demonstrativo|anexo", "demonstrativo_orcamentario"),
    (r"sumario|indice", "sumario_indice"),
    (r"expediente", "expediente"),
]

# subtipo pelo conteúdo (atos de pessoal costumam ser portarias/decretos)
SUBTIPOS: list[tuple[str, str]] = [
    (r"\b(nomear|nomeia|nomeado|nomeada)\b", "nomeacao"),
    (r"\b(exonerar|exonera|exonerado|exonerada)\b", "exoneracao"),
    (r"\b(designar|designa)\b", "designacao"),
    (r"\b(dispensar|dispensa) .*(funcao|cargo|encargo)", "dispensa"),
    (r"\bferias\b", "ferias"),
    (r"\blicenca\b", "concessao_licenca"),
    (r"\bdiarias?\b|passage", "concessao_diarias_passagens"),
    (r"progressao|promocao por", "progressao_funcional"),
    (r"gratificac", "gratificacao"),
    (r"aposentad", "aposentadoria"),
    (r"credito (adicional )?(suplementar|especial)|suplementa dotac", "credito_suplementar"),
]


def classifica(titulo: str, texto: str) -> tuple[str, str | None]:
    t = sem_acento(titulo).lower()
    tipo = next((v for k, v in TIPOS if re.search(k, t)), "outro")
    sub = None
    if tipo in {"portaria", "decreto", "resolucao", "ato_normativo_generico", "lei"}:
        corpo = sem_acento(texto[:1500]).lower()
        sub = next((v for k, v in SUBTIPOS if re.search(k, corpo)), None)
    return tipo, sub


RE_NUM = re.compile(r"\bn(?:[º°o]|ú?mero|\.º|\.°|r)?\s*[\.:]?\s*(\d[\d\.\-/]*[A-Za-z0-9/\-]*)", re.I)


def numero(titulo: str) -> str | None:
    m = RE_NUM.search(titulo)
    if m:
        return m.group(1).rstrip(".,-/")
    m = re.search(r"\b(\d{1,6}/\d{2,4})\b", titulo)
    return m.group(1) if m else None


RE_DATA_EXT = re.compile(r"(\d{1,2})[º°o]?\s+de\s+([a-zç]+)\s+de\s+(\d{4})", re.I)
RE_DATA_NUM = re.compile(r"\b(\d{1,2})[/.](\d{1,2})[/.](\d{4})\b")


def _iso(d, m, a) -> str | None:
    try:
        d, m, a = int(d), int(m), int(a)
        if 1 <= d <= 31 and 1 <= m <= 12 and 1990 <= a <= 2100:
            return f"{a:04d}-{m:02d}-{d:02d}"
    except ValueError:
        pass
    return None


def _datas_ext(s: str) -> list[str]:
    out = []
    for m in RE_DATA_EXT.finditer(s):
        mes = MESES.get(sem_acento(m.group(2)).lower())
        r = _iso(m.group(1), mes, m.group(3)) if mes else None
        if r:
            out.append(r)
    return out


def data_ato(titulo: str, texto: str) -> str | None:
    """Data do título ("DE 5 DE NOVEMBRO DE 2026"); senão, a última data do fecho do ato."""
    d = _datas_ext(titulo)
    if d:
        return d[0]
    cauda = texto[-700:]
    d = _datas_ext(cauda)
    if d:
        return d[-1]
    ms = list(RE_DATA_NUM.finditer(cauda))
    return _iso(*ms[-1].groups()) if ms else None


INICIO_CORPO = re.compile(
    r"^(o|a|os|as)\s+(prefeit|secret[aá]ri|president|diretor|superintendent|gestor|controlador|"
    r"procurador|coordenador|chefe|ordenador|vice|pregoeir|agente|munic[ií]pio|c[aâ]mara|fundo|"
    r"comiss|instituto|consórcio|consorcio)|"
    r"^(considerando|faço saber|fa[çc]o saber|resolve|decreta|art\. ?1|o (sr|senhor)|a (sra|senhora)|"
    r"[A-ZÁÉÍÓÚÂÊÔÃÕÇ ]{5,}, (prefeit|secret))", re.I)


def ementa(tipo: str, paragrafos: list[str]) -> str | None:
    """Ementa = 1º parágrafo após o título, em atos normativos, se for curto e não for o preâmbulo."""
    if not paragrafos:
        return None
    p = paragrafos[0].strip()
    m = re.match(r"ementa\s*:\s*(.+)", p, re.I | re.S)
    if m:
        return m.group(1).strip()[:800]
    if tipo not in {"decreto", "lei", "portaria", "portaria_conjunta", "resolucao", "instrucao_normativa",
                    "decreto_legislativo", "ato_normativo_generico", "credito_suplementar", "medida_provisoria"}:
        return None
    if INICIO_CORPO.search(p) or len(p) > 700 or len(p) < 15:
        return None
    return p.strip(" \"“”")


CARGOS = re.compile(
    r"\b(prefeit[oa]|vice-prefeit|secret[aá]ri[oa]|presidente|diretor[a]?|pregoeir[oa]|agente de contrata|"
    r"coordenador[a]?|superintendente|procurador[a]?|chefe|gestor[a]?|controlador[a]?|assessor[a]?|"
    r"tesoureir[oa]|ordenador[a]? de despesa|gerente|comandante|ouvidor|contador[a]?|subsecret|"
    r"membro|relator|fiscal de contrato|respons[aá]vel|interventor|administrador[a]?)", re.I)
NOME = re.compile(r"^[A-ZÁÉÍÓÚÂÊÔÃÕÇÜ][A-Za-zÁÉÍÓÚÂÊÔÃÕÇÜáéíóúâêôãõçü'\.]+(\s+(d[aeo]s?|e|[A-ZÁÉÍÓÚÂÊÔÃÕÇÜ][A-Za-zÁÉÍÓÚÂÊÔÃÕÇÜáéíóúâêôãõçü'\.]*)){1,7}$")
NAO_NOME = re.compile(r"\b(prefeitura|munic[ií]pio|secretaria|estado|gabinete|publique|cumpra|registre|"
                      r"diário|diario|oficial|anexo|total|art|valor|contrat|cnpj|cpf|edital|objeto|"
                      r"administra[cç][aã]o|departamento|divis[aã]o|obras|informa[cç][aã]o|comunica[cç][aã]o|"
                      r"finan[cç]as|manuten[cç][aã]o|unidades?|meio ambiente|trabalho|deferido|indeferido|"
                      r"vinculad[oa]|projetos|hospitalar(?:es)?|pertencentes?|coordenadoria|supervis[aã]o)\b", re.I)
RE_FIO = re.compile(r"^[─━_\-=\s]+$")


# metadados que alguns diários (DOM SP) põem depois da assinatura
RE_CAUDA_LIXO = re.compile(
    r"^([─━_\-=\s]+|data de publica[cç][aã]o|\d{1,2}/\d{1,2}/\d{2,4}|\d{5,}|.*\(n[uú]mero do documento sei\)"
    r"|[ií]ntegra do contrato.*|sei\)|p[aá]gina \d+.*)$", re.I)
RE_DOC_FUNCIONAL = re.compile(r"^(RF|R\.F\.|matr[ií]cula|mat\.)\s*[:nº.]*\s*[\d.\-/ ]+$", re.I)
NOME_INLINE = re.compile(
    r"([A-ZÁÉÍÓÚÂÊÔÃÕÇ][a-záéíóúâêôãõç]+(?:\s+(?:d[aeo]s?|e|[A-ZÁÉÍÓÚÂÊÔÃÕÇ][a-záéíóúâêôãõç]+)){1,6})"
    r"\s+[–—-]\s+(.{3,90})$")


def _eh_nome(t: str) -> bool:
    return bool(NOME.match(t) and not NAO_NOME.search(t) and not CARGOS.search(t)
                and len(t) <= 60 and not re.search(r"\d|\|", t)
                and not re.search(r"[a-zà-ú]\.[A-ZÀ-Ú]", t))  # "Jurídica.Samuel": prefixo colado


def _cargo_ok(c: str) -> bool:
    return bool(CARGOS.search(c) and len(c) < 120 and "|" not in c
                and not re.search(r"\d{1,2}/\d{1,2}/\d{2,4}", c))


def _limpa_linha_nome(l: str) -> str:
    """Tira prefixo colado ("...couber.Samuel X", "755.123-1.Hilda X") e sufixo de RF ("Nome - RF 123")."""
    m = re.search(r"[\wà-ú\d)]\.(?=[A-ZÀ-Ú][a-zà-ú])", l)
    while m:
        l = l[m.end():]
        m = re.search(r"[\wà-ú\d)]\.(?=[A-ZÀ-Ú][a-zà-ú])", l)
    l = re.sub(r"\s*[–—-]?\s*(RF|R\.F\.|matr[ií]cula)\s*[:nº.]*\s*[\d.\-/ ]+$", "", l, flags=re.I)
    return l.strip()


def assinantes(linhas: list[str]) -> list[str]:
    """Procura pares (NOME, cargo) nas últimas linhas do ato."""
    cauda = [l.strip() for l in linhas if l.strip() and not RE_FIO.match(l.strip())]
    while cauda and RE_CAUDA_LIXO.match(cauda[-1]):
        cauda.pop()
    cauda = cauda[-14:]
    achados = []
    for i, l in enumerate(cauda):
        l2 = re.sub(r"\s*\((assinado|assinatura).*$", "", l, flags=re.I).strip(" ,;/")
        if not _eh_nome(l2) and _eh_nome(_limpa_linha_nome(l2)):
            l2 = _limpa_linha_nome(l2)
        prox = cauda[i + 1].strip() if i + 1 < len(cauda) else ""
        # "Nome – Cargo" na mesma linha
        m = re.match(r"^(.{5,60}?)\s+[–—-]\s+(.{3,80})$", l2)
        if m and _eh_nome(m.group(1).strip()) and _cargo_ok(m.group(2)):
            achados.append(f"{m.group(1).strip()} ({m.group(2).strip()})")
            continue
        if not _eh_nome(l2):
            # "...mais couber.Samuel Ralize de Godoy - Secretário" / "Municipal de Educação"
            m = NOME_INLINE.search(l2)
            if m and i >= len(cauda) - 4 and _eh_nome(m.group(1)) and _cargo_ok(m.group(2)):
                cargo = m.group(2).strip()
                if prox and len(prox) < 60 and not CARGOS.search(prox) and not _eh_nome(prox):
                    cargo += " " + prox
                achados.append(f"{m.group(1)} ({cargo})")
            continue
        # nome / [RF: ...] / [-] cargo
        j = i + 1
        if j < len(cauda) and RE_DOC_FUNCIONAL.match(cauda[j]):
            j += 1
        if j < len(cauda):
            cargo = cauda[j].lstrip("-–— ").strip()
            if _cargo_ok(cargo):
                achados.append(f"{l2} ({cargo})")
    vistos, out = set(), []
    for a in achados:
        if a not in vistos:
            vistos.add(a); out.append(a)
    return out


def numero_processo(texto: str) -> str | None:
    m = re.search(r"processo(?: administrativo| licitat[oó]rio| sei)?\s*(?:n[º°o.]*|nº)\s*[:.]?\s*([\d][\d\.\-/]{3,})", texto, re.I)
    if m:
        return m.group(1).rstrip(".-/")
    # número SEI solto (DOM SP: "6046.2026/0000006-7")
    m = re.search(r"\b(\d{4}\.\d{4}/\d{7}-\d)\b", texto)
    return m.group(1) if m else None
