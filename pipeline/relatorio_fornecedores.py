"""Relatório da coleta nos sites dos fornecedores (Instar, NucleoGov, KingPage, CR2).

Uso:
  python3 -m pipeline.relatorio_fornecedores > data/final/relatorio_fornecedores.md
"""

from __future__ import annotations

from .relatorio_lote import tabela
from . import db

F = "('instar', 'nucleogov', 'kingpage', 'cr2')"

CONSULTAS = {
    "Cobertura por fornecedor (municípios do mapa)": """
        SELECT fonte, count(*) AS municipios_mapa,
               count(*) FILTER (WHERE status = 'coberto_qd') AS ja_no_qd,
               count(*) FILTER (WHERE status = 'sem_modulo') AS diario_em_outro_lugar,
               count(*) FILTER (WHERE status = 'erro') AS erro_acesso,
               count(*) FILTER (WHERE status = 'ok') AS modulo_com_diario,
               count(*) FILTER (WHERE status = 'ok' AND edicoes_janela > 0) AS publicaram_na_janela,
               sum(edicoes_janela) AS edicoes_janela
        FROM fontes_municipio GROUP BY 1 ORDER BY 2 DESC""",
    "Onde está o diário quando não é no módulo do fornecedor (links do mapa)": """
        SELECT coalesce(destino, '(site sem link de diário)') AS destino, count(*) AS municipios,
               string_agg(DISTINCT fonte, ', ') AS fornecedores
        FROM fontes_municipio WHERE status = 'sem_modulo' GROUP BY 1 ORDER BY 2 DESC""",
    "Municípios com módulo mas sem edição na janela (última publicação)": f"""
        SELECT fonte, municipio, uf, ultima_publicacao FROM fontes_municipio
        WHERE status = 'ok' AND coalesce(edicoes_janela, 0) = 0 ORDER BY fonte, ultima_publicacao DESC""",
    "Processamento por fornecedor": f"""
        SELECT e.fonte, count(*) AS edicoes,
               count(*) FILTER (WHERE e.status = 'processado') AS processadas,
               count(*) FILTER (WHERE e.status = 'erro') AS erro,
               round(100.0 * count(*) FILTER (WHERE e.status = 'erro') / count(*), 1) AS pct_erro,
               count(*) FILTER (WHERE e.status IN ('pendente', 'processando')) AS pendentes,
               count(DISTINCT e.territory_id) FILTER (WHERE d.n_atos > 0) AS municipios_com_atos,
               sum(d.n_paginas) AS paginas, sum(d.n_atos) AS atos,
               round(avg(d.n_atos), 1) AS atos_por_diario,
               count(*) FILTER (WHERE d.n_atos = 0) AS diarios_sem_ato,
               count(*) FILTER (WHERE d.paginas_ocr > 0) AS diarios_com_ocr,
               round(avg(d.segundos)::numeric, 1) AS seg_por_diario,
               round(sum(e.bytes) / 1e6) AS mb_baixados
        FROM edicoes e LEFT JOIN diarios d ON d.edicao_id = e.id
        WHERE e.fonte IN {F} GROUP BY 1 ORDER BY 2 DESC""",
    "Segmentador usado": f"""
        SELECT e.fonte, d.segmentador, count(*) AS diarios, sum(d.n_atos) AS atos
        FROM diarios d JOIN edicoes e ON e.id = d.edicao_id WHERE e.fonte IN {F}
        GROUP BY 1, 2 ORDER BY 1, 3 DESC""",
    "Qualidade dos campos (% dos atos)": f"""
        SELECT e.fonte, count(*) AS atos,
               round(100.0 * count(*) FILTER (WHERE a.tipo_ato = 'outro') / count(*), 1) AS tipo_outro,
               round(100.0 * count(*) FILTER (WHERE a.numero_ato IS NOT NULL) / count(*), 1) AS com_numero,
               round(100.0 * count(*) FILTER (WHERE a.ementa IS NOT NULL) / count(*), 1) AS com_ementa,
               round(100.0 * count(*) FILTER (WHERE a.assinantes <> '[]'::jsonb) / count(*), 1) AS com_assinante
        FROM atos a JOIN edicoes e ON e.id = a.edicao_id WHERE e.fonte IN {F} GROUP BY 1 ORDER BY 2 DESC""",
    "Tipos de ato mais comuns": f"""
        SELECT a.tipo_ato, count(*) AS atos FROM atos a JOIN edicoes e ON e.id = a.edicao_id
        WHERE e.fonte IN {F} GROUP BY 1 ORDER BY 2 DESC LIMIT 20""",
    "Erros de processamento": f"""
        SELECT fonte, split_part(split_part(erro, E'\\n', 1), ':', 1) AS tipo, count(*) AS edicoes,
               min(split_part(erro, E'\\n', 1)) AS exemplo
        FROM edicoes WHERE fonte IN {F} AND status = 'erro' GROUP BY 1, 2 ORDER BY 3 DESC""",
    "Municípios por UF (com atos extraídos)": f"""
        SELECT e.uf, count(DISTINCT e.territory_id) AS municipios, count(*) AS diarios, sum(d.n_atos) AS atos
        FROM edicoes e JOIN diarios d ON d.edicao_id = e.id WHERE e.fonte IN {F}
        GROUP BY 1 ORDER BY 2 DESC""",
}


def main() -> None:
    with db.conecta() as con:
        print("# Coleta nos sites dos fornecedores: relatório\n")
        for titulo, sql in CONSULTAS.items():
            print(f"## {titulo}\n")
            print(tabela(con.execute(sql).fetchall()))


if __name__ == "__main__":
    main()
