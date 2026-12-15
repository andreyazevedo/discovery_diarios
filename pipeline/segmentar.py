"""Etapa 2a: linhas ordenadas -> atos.

Dois segmentadores:
  * `sigpub`: diários do sistema SIGPub/diariomunicipal.com.br (e clones, como o de
    Maceió). Cada publicação termina com "Publicado por: <nome> / Código Identificador:XXXX"
    e começa com um cabeçalho centralizado "ESTADO DE X / ENTIDADE / ÓRGÃO - TÍTULO".
  * `generico`: sites próprios. Um ato começa numa linha de título ("DECRETO Nº ...",
    "AVISO DE LICITAÇÃO", "EXTRATO DO CONTRATO ...") em caixa alta/negrito, após espaço
    vertical; linhas de órgão ("SECRETARIA MUNICIPAL DE ...") imediatamente antes do
    título são o cabeçalho desse ato.

O segmentador é escolhido automaticamente (sigpub se houver >= 3 "Código Identificador").
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .campos import numero as _numero
from .campos import sem_acento
from .extrair import Linha

# ------------------------------------------------------------------ estrutura comum


@dataclass
class AtoBruto:
    linhas: list[Linha]
    titulo: str
    cabecalho: list[str] = field(default_factory=list)
    entidade: str | None = None   # "PREFEITURA MUNICIPAL DE X", "CONSÓRCIO ..."
    orgao: str | None = None
    poder: str = "executivo"
    parser: str = ""
    publicado_por: str | None = None
    codigo_identificador: str | None = None
    corpo_inicio: int = 0         # índice em `linhas` onde começa o corpo (após título)
    alertas: list[str] = field(default_factory=list)

    @property
    def texto(self) -> str:
        return "\n".join(l.texto for l in self.linhas)

    @property
    def pagina_inicial(self) -> int:
        return self.linhas[0].pagina

    @property
    def pagina_final(self) -> int:
        return self.linhas[-1].pagina

    def paragrafos_corpo(self) -> list[str]:
        out, cur = [], []
        for l in self.linhas[self.corpo_inicio:]:
            if cur and l.gap_antes > 0.6 * max(l.tam, 6):
                out.append(" ".join(cur)); cur = []
            cur.append(l.texto)
        if cur:
            out.append(" ".join(cur))
        return out


def _caixa_alta(s: str) -> float:
    letras = [c for c in s if c.isalpha()]
    return sum(c.isupper() for c in letras) / len(letras) if letras else 0.0


def _compacto(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", sem_acento(s).lower())


KW_TITULO = (
    r"(\d{1,2}[º°ªo]\s+TERMOS?|DECRETOS?|PORTARIAS?|LEIS?|LEI COMPLEMENTAR|LEI ORDIN[AÁ]RIA|RESOLU[CÇ][AÃ]O|RESOLU[CÇ][OÕ]ES|"
    r"INSTRU[CÇ][AÃ]O NORMATIVA|MEDIDA PROVIS[OÓ]RIA|EXTRATOS?|RESUMO|AVISOS?|EDITA(L|IS)|ERRATAS?|"
    r"RETIFICA[CÇ][AÃ]O|REPUBLICA[CÇ][AÃ]O|TERMOS?|ATAS?|ATOS?|HOMOLOGA[CÇ][AÃ]O|ADJUDICA[CÇ][AÃ]O|"
    r"RESULTADOS?|CONVOCA[CÇ][AÃ]O|COMUNICADOS?|CONTRATOS?|DESPACHOS?|DECIS[AÃ]O|NOTIFICA[CÇ][AÃ]O|"
    r"INTIMA[CÇ][AÃ]O|RATIFICA[CÇ][AÃ]O|DISPENSA|INEXIGIBILIDADE|PREG[AÃ]O|CONCORR[EÊ]NCIA|"
    r"CHAMAMENTO|CREDENCIAMENTO|LICITA[CÇ][AÃ]O|PROCESSO|PARECER|RELAT[OÓ]RIO|BALANCETE|"
    r"DEMONSTRATIVO|RREO|RGF|BALAN[CÇ]O|CHAMADA|LISTA|CLASSIFICA[CÇ][AÃ]O|JULGAMENTO|AUTORIZA[CÇ][AÃ]O|ORDEM DE|"
    r"LEIL[AÃ]O|COTA[CÇ][AÃ]O|S[UÚ]MULA|ANEXO|CRONOGRAMA|PUBLICA[CÇ][AÃ]O|PRORROGA[CÇ][AÃ]O|"
    r"REVOGA[CÇ][AÃ]O|ANULA[CÇ][AÃ]O|CANCELAMENTO|SUSPENS[AÃ]O|APOSTILAMENTO|ACORDO|CONV[EÊ]NIO|"
    r"DELIBERA[CÇ][AÃ]O|AUDI[EÊ]NCIA P[UÚ]BLICA|CONSULTA P[UÚ]BLICA|LICEN[CÇ]A|ALVAR[AÁ]|"
    r"PROJETO DE LEI|MENSAGEM|INSTRU[CÇ][AÃ]O|EMENDA|CERTID[AÃ]O|DECLARA[CÇ][AÃ]O|"
    r"RECONHECIMENTO|TOMADA DE PRE[CÇ]OS|SOLICITA[CÇ][AÃ]O)\b"
)
RE_KW = re.compile(r"^\s*" + KW_TITULO, re.I)

# Rótulos de seção (sem número): servem de contexto, não abrem ato.
RE_SECAO = re.compile(
    r"^(DECRETOS?|PORTARIAS?|LEIS?|RESOLU[CÇ](?:[AÃ]O|[OÕ]ES)|EXTRATOS?(?: DE CONTRATOS?)?|AVISOS?|"
    r"EDITAIS|LICITA[CÇ](?:[AÃ]O|[OÕ]ES)|CONTRATOS?|TERMOS? ADITIVOS?|ERRATAS?|ATOS?( D[OE].*)?|"
    r"ATOS OFICIAIS|PODER (EXECUTIVO|LEGISLATIVO)|ADMINISTRA[CÇ][AÃ]O (DIRETA|INDIRETA)|"
    r"GABINETE D[OA] PREFEIT[OA]|DESPACHOS?( D[OA] .*)?|OUTROS ATOS|CONV[EÊ]NIOS|PUBLICA[CÇ](?:[AÃ]O|[OÕ]ES)( DIVERSAS)?|"
    r"DIVERSOS|EXECUTIVO|LEGISLATIVO|LICITA[CÇ][OÕ]ES E CONTRATOS|COMPRAS( E LICITA[CÇ][OÕ]ES)?|"
    r"CONCURSOS?( P[UÚ]BLICOS?)?|RECURSOS HUMANOS|PESSOAL)\s*:?$", re.I)

RE_ORGAO = re.compile(
    r"^(PREFEITURA|MUNIC[IÍ]PIO D|SECRETARIA|SEC\.|GABINETE|FUNDO|INSTITUTO|AUTARQUIA|SERVI[CÇ]O|"
    r"SUPERINTEND[EÊ]NCIA|COMPANHIA|EMPRESA|FUNDA[CÇ][AÃ]O|AG[EÊ]NCIA|CONTROLADORIA|PROCURADORIA|"
    r"COORDENADORIA|DEPARTAMENTO|DIRETORIA|C[AÂ]MARA MUNICIPAL|C[AÂ]MARA DE|CONS[OÓ]RCIO|"
    r"COMISS[AÃ]O|CONSELHO|SUBPREFEITURA|ADMINISTRA[CÇ][AÃ]O REGIONAL|AUTORIDADE|GUARDA|"
    r"HOSPITAL|COMANDO|OUVIDORIA|ASSESSORIA|CENTRAL DE|SETOR DE|DIVIS[AÃ]O|N[UÚ]CLEO|"
    r"UNIDADE|ESTADO D[EO] )", re.I)

RE_LEGISLATIVO = re.compile(r"^(PODER LEGISLATIVO|C[AÂ]MARA MUNICIPAL|C[AÂ]MARA DE VEREADORES|LEGISLATIVO)\b", re.I)
RE_EXECUTIVO = re.compile(r"^(PODER EXECUTIVO|PREFEITURA|EXECUTIVO|GABINETE D[OA] PREFEIT)", re.I)

RE_SUMARIO = re.compile(r"(\.{5,}|…{2,}|_{5,}|\s\d{1,3}$)")


def _entidade_info(ent: str | None) -> tuple[str | None, str]:
    """(municipio, poder) a partir do nome da entidade do cabeçalho."""
    if not ent:
        return None, "executivo"
    poder = "legislativo" if re.search(r"C[AÂ]MARA", ent, re.I) else "executivo"
    m = re.search(r"(?:PREFEITURA MUNICIPAL|MUNIC[IÍ]PIO|PREFEITURA|C[AÂ]MARA MUNICIPAL|C[AÂ]MARA DE VEREADORES)"
                  r"\s+(?:DE|DO|DA|DOS|DAS)\s+([^\-–/,]+)", ent, re.I)
    if m and not re.search(r"CONS[OÓ]RCIO|ASSOCIA", ent[:m.start() + 1], re.I):
        nome = m.group(1).strip().rstrip(".")
        return nome.title().replace(" De ", " de ").replace(" Do ", " do ").replace(" Da ", " da ") \
                   .replace(" Dos ", " dos ").replace(" Das ", " das "), poder
    return None, poder


# ------------------------------------------------------------------ SIGPub

UFS_NOMES = sorted((_compacto(x) for x in (
    "do Acre", "de Alagoas", "do Amapá", "do Amazonas", "da Bahia", "do Ceará", "do Espírito Santo",
    "de Goiás", "do Maranhão", "de Mato Grosso do Sul", "de Mato Grosso", "de Minas Gerais", "do Pará",
    "da Paraíba", "do Paraná", "de Pernambuco", "do Piauí", "do Rio de Janeiro", "do Rio Grande do Norte",
    "do Rio Grande do Sul", "de Rondônia", "de Roraima", "de Santa Catarina", "de São Paulo", "de Sergipe",
    "do Tocantins", "do Mato Grosso do Sul", "do Mato Grosso")), key=len, reverse=True)

RE_COD = re.compile(r"^C[oó]digo Identificador\s*:?\s*([A-Z0-9]{6,12})\s*$", re.I)
RE_PUB = re.compile(r"^Publicado por\s*:?\s*$", re.I)


def eh_sigpub(linhas: list[Linha]) -> bool:
    n = sum(1 for l in linhas if RE_COD.match(l.texto))
    return n >= 3 or (n >= 1 and n >= len({l.pagina for l in linhas}))


def _e_cabecalho(l: Linha) -> bool:
    sem_letras = not any(c.isalpha() for c in l.texto)
    return ((l.centralizada and (_caixa_alta(l.texto) > 0.5 or sem_letras))
            or (l.negrito and (_caixa_alta(l.texto) > 0.6 or sem_letras)))


def _divide_orgao_titulo(resto: list[str]) -> tuple[str | None, str]:
    if not resto:
        return None, ""
    junto = " ".join(resto)
    # formato em linhas separadas (variante WeasyPrint): título começa na 1ª linha com palavra-chave
    for k in range(1, len(resto)):
        if RE_KW.match(resto[k]) and not RE_KW.match(resto[0]):
            return " ".join(resto[:k]).strip(), " ".join(resto[k:]).strip()
    # formato "ÓRGÃO - TÍTULO" no mesmo parágrafo (variante Word)
    for m in re.finditer(r"\s[-–]\s", junto):
        if RE_KW.match(junto[m.end():]) and not RE_KW.match(junto[:m.start()]):
            return junto[:m.start()].strip(), junto[m.end():].strip()
    if RE_KW.match(resto[0]):
        return None, junto
    if len(resto) == 1:
        return None, resto[0]
    return resto[0], " ".join(resto[1:])


def segmenta_sigpub(linhas: list[Linha], toc: list | None = None) -> tuple[list[AtoBruto], list[Linha]]:
    entidades_toc = set()
    for nivel, tit, _pg in (toc or []):
        if nivel == 1:
            c = _compacto(tit)
            for uf in UFS_NOMES:
                if c.startswith("estado" + uf):
                    c = c[len("estado" + uf):]
                    break
            entidades_toc.add(c)

    blocos, cur = [], []
    for l in linhas:
        cur.append(l)
        if RE_COD.match(l.texto):
            blocos.append(cur); cur = []
    sobra = cur

    atos, entidade = [], None
    descartado: list[Linha] = []
    for bi, bloco in enumerate(blocos):
        cod = RE_COD.match(bloco[-1].texto).group(1)
        # rodapé "Publicado por: <nome>"
        ip = max((i for i, l in enumerate(bloco) if RE_PUB.match(l.texto)), default=None)
        publicador = bloco[ip + 1].texto if ip is not None and ip + 1 < len(bloco) - 1 else None
        corpo = bloco[:ip] if ip is not None else bloco[:-1]
        # o 1º bloco traz o expediente do diário antes do 1º "ESTADO DE"
        if bi == 0:
            ie = next((i for i, l in enumerate(corpo) if re.match(r"^ESTADO D[EO]\s", l.texto) and _e_cabecalho(l)), 0)
            descartado += corpo[:ie]
            corpo = corpo[ie:]
        if not corpo:
            continue
        # cabeçalho = linhas iniciais centralizadas/negrito em caixa alta
        # O cabeçalho tem no máximo 2 parágrafos: [ESTADO DE X / ENTIDADE] e [ÓRGÃO / TÍTULO];
        # o que vem depois do salto vertical seguinte já é corpo (ementa em caixa alta etc.)
        # O cabeçalho vai até o fim do parágrafo em que o título começa (linha com palavra-chave,
        # ou "ÓRGÃO - TÍTULO"); o que vem depois do salto vertical seguinte já é corpo
        # (ementa em caixa alta, título repetido etc.).
        nh, viu_titulo = 0, False
        estado = bool(re.match(r"^ESTADO D[EO]\s", corpo[0].texto))
        par_atual = []
        while nh < len(corpo) and nh < 14 and _e_cabecalho(corpo[nh]):
            l = corpo[nh]
            if nh > 0 and l.gap_antes > 0.6 * max(l.tam, 6):
                if viu_titulo:
                    break
                par_atual = []
            par_atual.append(l.texto)
            if not (estado and nh <= 1) and (RE_KW.match(l.texto) or re.search(r"\s[-–]\s" + KW_TITULO, l.texto, re.I)):
                viu_titulo = True
            nh += 1
        cab = corpo[:nh]
        alertas = []
        if nh == 0:
            nh = 1; cab = corpo[:1]; alertas.append("sem_cabecalho_centralizado")
        txt = [l.texto for l in cab]
        resto = txt
        if re.match(r"^ESTADO D[EO]\s", txt[0], re.I):
            resto = txt[1:]
            k_ent = None
            if entidades_toc:  # usa os bookmarks para achar exatamente as linhas da entidade
                for k in range(1, len(resto) + 1):
                    if _compacto(" ".join(resto[:k])) in entidades_toc:
                        k_ent = k
                        break
            if k_ent is None:   # sem bookmarks: entidade = parágrafo até o 1º salto vertical
                k_ent = 1
                while k_ent < len(resto) and cab[1 + k_ent].gap_antes < 0.6 * max(cab[1 + k_ent].tam, 6):
                    k_ent += 1
                if k_ent >= len(resto):
                    k_ent = 1
            entidade = " ".join(resto[:k_ent]).strip()
            resto = resto[k_ent:]
        orgao, titulo = _divide_orgao_titulo(resto)
        if not titulo:
            titulo = corpo[nh].texto if nh < len(corpo) else ""
            alertas.append("titulo_ausente")
        _, poder = _entidade_info(entidade)
        atos.append(AtoBruto(linhas=corpo, titulo=titulo, cabecalho=txt, entidade=entidade, orgao=orgao,
                             poder=poder, parser="sigpub", publicado_por=publicador,
                             codigo_identificador=cod, corpo_inicio=nh, alertas=alertas))
    if sobra and sum(len(l.texto) for l in sobra) > 200:
        # texto depois do último código identificador (não deveria existir)
        descartado += sobra
    return atos, descartado


# ------------------------------------------------------------------ genérico

def _pagina_sumario(linhas: list[Linha]) -> set[int]:
    por_pag: dict[int, list[Linha]] = {}
    for l in linhas:
        por_pag.setdefault(l.pagina, []).append(l)
    out = set()
    for p, ls in por_pag.items():
        if len(ls) >= 8 and sum(1 for l in ls if RE_SUMARIO.search(l.texto)) > 0.3 * len(ls):
            out.add(p)
        elif any(re.match(r"^\s*(S\s?U\s?M\s?[AÁ]\s?R\s?I\s?O|[IÍ]NDICE)\s*$", l.texto, re.I) for l in ls[:15]):
            if sum(1 for l in ls if RE_SUMARIO.search(l.texto)) > 0.15 * len(ls):
                out.add(p)
    return out


# Palavras-chave "fortes" abrem ato sozinhas; as fracas (ANEXO, PROCESSO, LISTA, ...) só se a
# linha trouxer um número de ato. ANEXO nunca abre ato: é parte do ato anterior.
RE_KW_FORTE = re.compile(
    r"^\s*(DECRETO|PORTARIA|LEI\b|LEI COMPLEMENTAR|RESOLU[CÇ][AÃ]O|INSTRU[CÇ][AÃ]O NORMATIVA|MEDIDA PROVIS|"
    r"EXTRATO|RESUMO D|AVISO|EDITAL|ERRATA|RETIFICA[CÇ][AÃ]O|REPUBLICA[CÇ][AÃ]O|ATO\b|ATA D[AEO]|"
    r"HOMOLOGA[CÇ][AÃ]O|ADJUDICA[CÇ][AÃ]O|RESULTADO|CONVOCA[CÇ][AÃ]O|COMUNICADO|TERMO D[EO] "
    r"(HOMOLOGA|ADJUDICA|RATIFICA|ADES|FOMENTO|COLABORA|COOPERA|APOSTILA|RESCIS|ADITIVO|CONTRATO|POSSE|DISPENSA|INEXIG|AUTORIZA|REVOGA|ANULA)|"
    r"\d+[º°oª]? TERMO|DESPACHO|DECIS[AÃ]O|NOTIFICA[CÇ][AÃ]O|INTIMA[CÇ][AÃ]O|RATIFICA[CÇ][AÃ]O|DISPENSA|"
    r"INEXIGIBILIDADE|PREG[AÃ]O|CONCORR[EÊ]NCIA|CHAMAMENTO|CREDENCIAMENTO|LEIL[AÃ]O|PROJETO DE LEI|"
    r"CONTRATO N|\d+[º°oª]? EDITAL|DELIBERA[CÇ][AÃ]O|RREO\b|RGF\b|RELAT[OÓ]RIO RESUMIDO|"
    r"RELAT[OÓ]RIO DE GEST[AÃ]O FISCAL|BALAN[CÇ]O (OR[CÇ]AMENT|PATRIMON|FINANC|GERAL))", re.I)
RE_TEM_NUMERO = re.compile(r"\bN[º°o]\.?\s*\d|N\.\s?º|\bn\.?\s?\d|\d+/\d{2,4}|\bN[UÚ]MERO\b", re.I)


def _titulo_forte(l: Linha, ant: Linha | None) -> bool:
    t = l.texto.strip()
    if not RE_KW.match(t) or len(t) > 180 or RE_SECAO.match(t):
        return False
    if re.match(r"^\s*ANEXOS?\b", t, re.I):
        return False
    if not RE_KW_FORTE.match(t) and not RE_TEM_NUMERO.search(t):
        return False
    if re.search(r"\.{4,}|…", t):
        return False
    alta = _caixa_alta(t) >= 0.65
    # título em caixa mista só vale em negrito, com palavra-chave forte e número, e sem a
    # linha anterior também em negrito (senão é continuação de um bloco em negrito)
    mista_negrito = (l.negrito and RE_KW_FORTE.match(t) and RE_TEM_NUMERO.search(t)
                     and (ant is None or not ant.negrito or ant.pagina != l.pagina
                          or RE_SECAO.match(ant.texto.strip()) or RE_SECAO_PLURAL.match(ant.texto.strip())))
    if not (alta or (l.negrito and _caixa_alta(t[:25]) >= 0.5) or mista_negrito):
        return False
    # precisa "parecer" início de bloco: espaço antes, negrito, centralizado ou topo de coluna
    destaque = l.negrito or l.centralizada or l.gap_antes > 0.45 * max(l.tam, 6) or ant is None
    if not destaque:
        return False
    # evita quebras de linha no meio de ementas em caixa alta: linha anterior em caixa alta
    # sem pontuação final, colada, e não sendo órgão/seção
    if ant is not None and l.gap_antes < 0.3 * max(l.tam, 6) and not l.negrito and not l.centralizada:
        a = ant.texto.strip()
        if _caixa_alta(a) > 0.65 and not re.search(r"[.:;]$", a) and not (RE_ORGAO.match(a) or RE_SECAO.match(a)):
            return False
    return True


RE_RUN_IN = re.compile(r"^(?P<t>[^a-z]{6,140}?)\s*(?:[-–—:]\s+|\.\s+)(?=.{0,15}[a-záéíóúãõç])")


def _titulo_embutido(l: Linha, ant: Linha | None) -> str | None:
    """Título "em linha" seguido do texto: "AVISO DE LICITAÇÃO - O Município de ... torna público"."""
    t = l.texto.strip()
    m = RE_RUN_IN.match(t)
    if not m or not RE_KW_FORTE.match(m.group("t")) or _caixa_alta(m.group("t")) < 0.8:
        return None
    if re.match(r"^\s*ANEXOS?\b", t, re.I):
        return None
    if ant is not None and l.gap_antes < 0.45 * max(l.tam, 6) and not l.negrito:
        return None
    return m.group("t").strip()


def _chave_titulo(t: str) -> str:
    t = re.sub(r"p[aá]gina:?\s*\|?\s*\d+\s*(/|de)\s*\d+", "", t, flags=re.I)
    return _compacto(t)


def _continua_titulo(titulo: str, l: Linha) -> bool:
    t = l.texto.strip()
    if l.gap_antes > 0.5 * max(l.tam, 6) or len(t) > 90:
        return False
    if _caixa_alta(t) < 0.6:
        return False
    return bool(re.search(r"(\bDE|,|-|–|N[º°o]\.?|/)\s*$", titulo.strip(), re.I)
                or re.match(r"^(DE\s|\d|[A-ZÇ]+ DE \d{4})", t))


def _e_contexto(l: Linha) -> bool:
    t = l.texto.strip()
    if len(t) > 150 or _caixa_alta(t) < 0.7:
        return False
    return bool(RE_ORGAO.match(t) or RE_SECAO.match(t))


# Delimitadores estruturais explícitos (quando existem, mandam mais que a heurística de título)
RE_DELIM_ABRE = re.compile(
    r"^(<#E\.G\.B#(?P<id1>\d+)#\d+#\d+>|Publica[cç][aã]o N[º°o]\s*(?P<id2>\d+)\s*[-–]\s*(?P<tit>.+)"
    # DOM São Paulo: "Despacho deferido | Documento: 148820793" (nº às vezes na linha seguinte)
    r"|(?P<tit3>[^|]{2,80}?)\s*\|\s*Documento:\s*(?P<id3>\d{6,})?)\s*$", re.I)
RE_SO_NUMERO = re.compile(r"^\d{6,}$")
RE_TIMBRE_MISTO = re.compile(r"^(Secretaria|Subprefeitura|Controladoria|Procuradoria|Companhia|Autarquia|"
                             r"Funda[cç][aã]o|Instituto|Hospital|Servi[cç]o|Ag[eê]ncia|Superintend[eê]ncia|"
                             r"Tribunal|C[aâ]mara|Fundo|Gabinete|Casa Civil)\b")


def _delim_id(md) -> str | None:
    return md.group("id1") or md.group("id2") or md.group("id3") or (
        ("doc:" + md.group("tit3")) if md.group("tit3") else None)


def _rouba_timbre_doc(atual: AtoBruto) -> list[Linha]:
    """DOM SP: o timbre (secretaria / unidade) vem ANTES da linha "Tipo | Documento:" e,
    sem esta função, ficaria no fim do ato anterior."""
    corpo = atual.linhas[atual.corpo_inicio:]
    k = 0
    while k < min(7, len(corpo) - 1):
        t = corpo[-1 - k].texto.strip()
        if (len(t) > 80 or re.search(r"[.;:]$|\d|:|@|https?:|www\.", t, re.I)
                or (t.endswith(",") and not RE_ORGAO.match(t)) or RE_DELIM_ABRE.match(t)
                or t.count(")") != t.count("(")):
            break
        if _caixa_alta(t) > 0.7 or RE_TIMBRE_MISTO.match(t):
            k += 1
            continue
        # continuação curta de timbre em caixa mista ("Secretaria Municipal da" / "Fazenda")
        prev = corpo[-2 - k].texto.strip() if k + 1 < len(corpo) else ""
        if len(t.split()) <= 3 and RE_TIMBRE_MISTO.match(prev):
            k += 2
            continue
        break
    if k == 0:
        return []
    roubadas = atual.linhas[-k:]
    del atual.linhas[-k:]
    return roubadas
RE_DELIM_FECHA = re.compile(r"^<#E\.G\.B#\d+#\d+#\d+/>$")


RE_SECAO_PLURAL = re.compile(r"^\s*(EXTRATOS|PORTARIAS|DECRETOS|LEIS|AVISOS|EDITAIS|RESOLU[CÇ][OÕ]ES|ATOS|"
                             r"ERRATAS|DESPACHOS|COMUNICADOS|CONVOCA[CÇ][OÕ]ES|HOMOLOGA[CÇ][OÕ]ES)\b", re.I)
RE_ANEXO = re.compile(r"^\s*ANEX[OI]S?\b", re.I)
RE_NORMATIVO = re.compile(
    r"^\s*(DECRETO|PORTARIA|LEI\b|RESOLU[CÇ][AÃ]O|EXTRATO|AVISO|ERRATA|RETIFICA|EDITAL D|ATA D|ATO\b|"
    r"DESPACHO|DECIS[AÃ]O|COMUNICADO|CONSULTA|NOTIFICA|CONVOCA|CHAMAMENTO|HOMOLOGA|ADJUDICA|RESULTADO|CERTID|"
    r"TERMO DE (HOMOLOGA|ADJUDICA|RATIFICA))", re.I)
RE_FISCAL = re.compile(r"^(.{0,40}\b)?(RREO|RGF)\b|RELAT[OÓ]RIO RESUMIDO|RELAT[OÓ]RIO DE GEST[AÃ]O FISCAL", re.I)


def _rouba_cabecalho(atual: AtoBruto) -> list[Linha]:
    """Linhas de órgão em caixa baixa no fim do ato anterior ("Secretaria de Turismo e Lazer"),
    separadas do corpo por um salto, são o cabeçalho do ato que começa agora."""
    corpo = atual.linhas[atual.corpo_inicio:]
    # timbre de seção do tipo "Secretaria X / ______ / Secretária FULANA" (Recife)
    for j in range(max(1, len(corpo) - 3), len(corpo)):
        if re.match(r"^_{10,}$", corpo[j].texto.strip()) and j >= 1:
            k = len(corpo) - (j - 1)
            roubadas = atual.linhas[-k:]
            del atual.linhas[-k:]
            return roubadas
    k = 0
    while k < min(4, len(corpo) - 1):
        l = corpo[-1 - k]
        t = l.texto.strip()
        if not (RE_ORGAO.match(t) and len(t) < 100 and not re.search(r"[.;,:]$", t)):
            break
        k += 1
    while k > 0:
        primeira = corpo[-k]
        anterior = corpo[-k - 1]
        if primeira.pagina != anterior.pagina or primeira.gap_antes > 0.6 * max(primeira.tam, 6):
            break
        k -= 1
    if k == 0:
        return []
    roubadas = atual.linhas[-k:]
    del atual.linhas[-k:]
    return roubadas


def _corpo_len(a: AtoBruto) -> int:
    return sum(len(x.texto) for x in a.linhas[a.corpo_inicio:])


def _funde(a: AtoBruto, b: AtoBruto) -> None:
    a.linhas.extend(b.linhas)
    a.alertas = sorted(set(a.alertas + b.alertas + ["fundido"]))


def _pos_processa(atos: list[AtoBruto]) -> list[AtoBruto]:
    out: list[AtoBruto] = []
    for b in atos:
        a = out[-1] if out else None
        if a is not None and "delimitador" not in b.parser:
            # relatórios fiscais (RREO/RGF) quebrados por anexo: um ato só
            if RE_FISCAL.search(a.titulo) and RE_FISCAL.search(b.titulo):
                _funde(a, b); continue
            # cabeçalho de processo + decisão/despacho sem número
            if (re.match(r"^\s*PROCESSO", a.titulo, re.I) and _corpo_len(a) < 600
                    and re.match(r"^\s*(DECIS|DESPACHO|PARECER)", b.titulo, re.I) and not _numero(b.titulo)):
                a.titulo = f"{b.titulo.strip()} - {a.titulo.strip()}"
                _funde(a, b); continue
            # mesmo título repetido logo após um ato quase vazio (cabeçalho-imagem, título duplicado)
            if _chave_titulo(a.titulo) == _chave_titulo(b.titulo) and _corpo_len(a) < 300:
                _funde(a, b); continue
        out.append(b)
    # sumário da capa: ato no início cujas linhas repetem títulos de atos posteriores
    titulos = [_compacto(x.titulo) for x in out]
    for i, a in enumerate(out[:3]):
        if a.pagina_inicial > 2:
            continue
        ls = [_compacto(x.texto) for x in a.linhas if len(_compacto(x.texto)) > 12]
        rep = sum(1 for c in ls if any(c[:40] in t or t[:40] in c for t in titulos[i + 1:] if t))
        if ls and rep >= 2 and rep >= 0.4 * len(ls):
            a.titulo = "SUMÁRIO"
            a.alertas.append("nao_ato")
    return out


def segmenta_generico(linhas: list[Linha]) -> tuple[list[AtoBruto], list[Linha]]:
    sumario = _pagina_sumario(linhas)
    # Com >= 3 delimitadores explícitos, só eles abrem atos (títulos internos, como os de
    # anexos de um decreto, deixam de quebrar a publicação).
    ids_delim = {_delim_id(m) for l in linhas if (m := RE_DELIM_ABRE.match(l.texto.strip()))}
    n_doc = sum(1 for l in linhas if (m := RE_DELIM_ABRE.match(l.texto.strip())) and m.group("tit3"))
    modo_delim = len(ids_delim) >= 3 if not n_doc else n_doc >= 20
    espera_id_doc = False
    secretaria_corrente: str | None = None
    id_atual = None
    pos_na_pagina: dict[int, int] = {}
    pag, k = None, 0
    for l in linhas:
        k = k + 1 if l.pagina == pag else 0
        pag = l.pagina
        pos_na_pagina[id(l)] = k
    # título de seção repetido no topo de 3+ páginas ("EXTRATOS DE CONTRATOS E CONVÊNIOS"):
    # é cabeçalho corrido, nunca título de ato
    topo: dict[str, set[int]] = {}
    for l in linhas:
        if pos_na_pagina[id(l)] < 4:
            topo.setdefault(_chave_titulo(l.texto), set()).add(l.pagina)
    corridos = {k for k, ps in topo.items() if len(ps) >= 3 and len(k) >= 20}
    # rodapé/cabeçalho corrido que escapou da limpeza (ex.: "Edital – Pregão Eletrônico
    # n.º 03/2026 – SRP – ..." no pé de cada página do edital)
    em_paginas: dict[str, set[int]] = {}
    for l in linhas:
        em_paginas.setdefault(_chave_titulo(l.texto), set()).add(l.pagina)
    repetidas = {k for k, ps in em_paginas.items() if len(ps) >= 3 and len(k) >= 20}
    atos: list[AtoBruto] = []
    descartado: list[Linha] = []
    buffer: list[Linha] = []
    atual: AtoBruto | None = None
    orgao_corrente: str | None = None
    poder = "executivo"
    ant: Linha | None = None
    em_titulo = False
    em_anexo = False

    def despeja_buffer():
        if atual is not None:
            atual.linhas.extend(buffer)
        else:
            descartado.extend(buffer)
        buffer.clear()

    for l in linhas:
        if l.pagina in sumario:
            descartado.append(l)
            continue
        t = l.texto.strip()
        if atual is not None and em_titulo and _continua_titulo(atual.titulo, l):
            atual.titulo += " " + t
            atual.linhas.append(l)
            atual.corpo_inicio = len(atual.linhas)
            ant = l
            continue
        em_titulo = False
        # delimitador explícito: fecha o ato corrente e força a abertura de um novo
        if espera_id_doc and RE_SO_NUMERO.match(t):
            atual.codigo_identificador = t
            atual.linhas.append(l)
            atual.corpo_inicio = len(atual.linhas)
            espera_id_doc = False
            ant = l
            continue
        espera_id_doc = False
        md = RE_DELIM_ABRE.match(t)
        if md and md.group("tit3") and not modo_delim:
            md = None
        if md and not md.group("tit3") and _delim_id(md) == id_atual:
            # mesmo delimitador repetido no topo de cada página da publicação
            if atual is not None:
                atual.linhas.append(l)
            ant = l
            continue
        if md:
            id_atual = _delim_id(md)
            if buffer:
                despeja_buffer()
            timbre = _rouba_timbre_doc(atual) if (md.group("tit3") and atual is not None) else []
            ctx = [x.texto.strip() for x in timbre]
            orgs = [c for c in ctx if RE_ORGAO.match(c)]
            atual = AtoBruto(linhas=timbre + [l], titulo=(md.group("tit") or md.group("tit3") or "").strip(),
                             cabecalho=ctx + [t], orgao=None, poder=poder,
                             parser="generico+delimitador", corpo_inicio=len(timbre) + 1)
            if md.group("tit3"):
                if ctx:
                    segs: list[str] = []
                    for c in ctx:
                        muda_caixa = segs and _caixa_alta(c) > 0.7 and _caixa_alta(segs[-1]) < 0.7
                        if not segs or muda_caixa or RE_ORGAO.match(c) or RE_TIMBRE_MISTO.match(c):
                            segs.append(c)
                        else:
                            segs[-1] += " " + c
                    if RE_TIMBRE_MISTO.match(segs[0]) or re.match(r"^(SECRETARIA|SUBPREFEITURA)", segs[0], re.I):
                        secretaria_corrente = segs[0]
                    elif secretaria_corrente:
                        segs.insert(0, secretaria_corrente)
                    orgao_corrente = " / ".join(segs)
                atual.orgao = orgao_corrente
                atual.codigo_identificador = md.group("id3")
                espera_id_doc = not md.group("id3")
            else:
                atual.alertas.append("aguardando_titulo")
            atos.append(atual)
            ant = l
            continue
        if RE_DELIM_FECHA.match(t):
            if atual is not None:
                atual.linhas.append(l)
            ant = l
            continue
        if atual is not None and "aguardando_titulo" in atual.alertas:
            # 1ª linha "de verdade" depois do delimitador: contexto ou título
            if _e_contexto(l) and not _titulo_forte(l, ant):
                atual.linhas.append(l)
                atual.cabecalho.append(t)
                ant = l
                continue
            atual.alertas.remove("aguardando_titulo")
            atual.cabecalho = atual.cabecalho[:1] + [c for c in atual.cabecalho[1:] if True]
            if not atual.titulo:
                atual.titulo = t
                em_titulo = True
            ctx = [c for c in atual.cabecalho[1:] if RE_ORGAO.match(c)]
            if ctx:
                atual.orgao = orgao_corrente = ctx[-1]
            atual.linhas.append(l)
            atual.corpo_inicio = len(atual.linhas)
            ant = l
            continue
        embutido = None if _titulo_forte(l, ant) else _titulo_embutido(l, ant)
        novo = bool(embutido or _titulo_forte(l, ant)) and not modo_delim
        # título idêntico a um dos últimos atos = cabeçalho corrido do documento (ex.: edital
        # com "PROCESSO ADMINISTRATIVO nº 09/2026" no topo de toda página): não abre ato
        if novo and not embutido and _chave_titulo(t) in repetidas and not _caixa_alta(t) >= 0.65:
            novo = False
        if novo and not embutido and pos_na_pagina.get(id(l), 99) < 4 and _chave_titulo(t) in corridos \
                and l.pagina != min(topo[_chave_titulo(t)]):
            novo = False
        if (novo and not embutido and RE_SECAO_PLURAL.match(t) and not RE_TEM_NUMERO.search(t)
                and _caixa_alta(t) > 0.7 and not re.search(r"\bDE \d{1,2}[º°]? DE [A-ZÇ]+ DE \d{4}", t, re.I)):
            # "EXTRATOS DE CONTRATOS E CONVÊNIOS", "PORTARIAS": nome de seção, vira contexto
            buffer.append(l)
            ant = l
            continue
        if (novo and pos_na_pagina.get(id(l), 99) < 4
                and any(_chave_titulo(embutido or t) == _chave_titulo(a.titulo) for a in atos[-3:])):
            novo = False
        if novo and em_anexo and atual is not None:
            # dentro dos anexos de um ato (edital, decreto com quadros), só abre ato novo um
            # título normativo com número diferente do ato-pai, ou um precedido de cabeçalho de órgão
            tit = embutido or t
            n_novo, n_pai = _numero(tit), _numero(atual.titulo)
            m_novo = RE_NORMATIVO.match(tit)
            fam_novo = m_novo.group(1).upper()[:6] if m_novo else None
            fam_pai = (atual.titulo.strip().upper()[:6])
            # ato típico de diário, com número próprio ou de outra família que o ato-pai
            # (ex.: "COMUNICADO" depois dos anexos de um "CHAMAMENTO PÚBLICO")
            normativo = (m_novo and ((n_novo and n_novo != n_pai) or (not n_novo and fam_novo != fam_pai))) or (
                RE_FISCAL.search(tit) and not RE_FISCAL.search(atual.titulo))
            if not (normativo or any(RE_ORGAO.match(b.texto) for b in buffer)):
                novo = False
        if novo:
            # ato anterior só com título (ex.: "AVISO DE LICITAÇÃO" seguido de "PREGÃO Nº 3/2026"):
            # é o mesmo ato, o 2º título é subtítulo
            if (atual is not None and not buffer
                    and sum(len(x.texto) for x in atual.linhas[atual.corpo_inicio:]) < 60):
                atual.linhas.append(l)
                atual.corpo_inicio = len(atual.linhas)
                ant = l
                continue
            if not buffer and atual is not None:
                buffer = _rouba_cabecalho(atual)
            ctx = [b.texto.strip() for b in buffer]
            for c in ctx:
                if RE_LEGISLATIVO.match(c):
                    poder = "legislativo"
                elif RE_EXECUTIVO.match(c):
                    poder = "executivo"
            orgs = [c for c in ctx if RE_ORGAO.match(c) and not re.match(r"^ESTADO D", c, re.I)]
            if orgs:
                orgao_corrente = orgs[-1]
            elif any(RE_LEGISLATIVO.match(c) or RE_EXECUTIVO.match(c) for c in ctx):
                # mudou de poder sem nomear órgão: não herda o órgão do bloco anterior
                orgao_corrente = next(c for c in ctx if RE_LEGISLATIVO.match(c) or RE_EXECUTIVO.match(c))
            atual = AtoBruto(linhas=buffer + [l], titulo=embutido or t, cabecalho=ctx + [embutido or t],
                             orgao=orgao_corrente,
                             entidade=next((c for c in ctx if re.match(r"^(PREFEITURA|MUNIC[IÍ]PIO D|C[AÂ]MARA)", c, re.I)), None),
                             poder=poder, parser="generico", corpo_inicio=len(buffer) + 1)
            atos.append(atual)
            buffer = []
            em_titulo = not embutido
            em_anexo = False
        elif _e_contexto(l) or (buffer and l.gap_antes < 0.5 * max(l.tam, 6) and len(t) < 100
                                and _caixa_alta(t) > 0.7 and not RE_KW.match(t)):
            # linha de órgão/seção, ou continuação de uma ("SECRETARIA DOS DIREITOS HUMANOS / E DA ASSISTÊNCIA SOCIAL")
            buffer.append(l)
        else:
            if buffer:
                despeja_buffer()
            if atual is not None:
                atual.linhas.append(l)
                if RE_ANEXO.match(t) and _caixa_alta(t) > 0.7 and len(t) < 140:
                    em_anexo = True
            else:
                descartado.append(l)
        ant = l
    despeja_buffer()
    return _pos_processa(atos), descartado


def segmenta(linhas: list[Linha], meta: dict) -> tuple[str, list[AtoBruto], list[Linha]]:
    if eh_sigpub(linhas):
        atos, desc = segmenta_sigpub(linhas, meta.get("toc"))
        return "sigpub", atos, desc
    atos, desc = segmenta_generico(linhas)
    return "generico", atos, desc
