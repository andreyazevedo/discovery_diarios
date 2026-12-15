"""Resumo da coleta em escala a partir do Postgres (volumes, erros, tempo por diário).

Uso:
  python3 -m pipeline.relatorio_lote > data/final/relatorio_lote.md
"""

from __future__ import annotations

from . import db

CONSULTAS = {
    "Fila de edições por status": """
        SELECT fonte, status, count(*) AS edicoes, round(sum(bytes) / 1e6, 1) AS mb
        FROM edicoes GROUP BY 1, 2 ORDER BY 1, 2""",
    "Volume processado": """
        SELECT count(*) AS diarios, sum(n_paginas) AS paginas, sum(n_atos) AS atos,
               count(DISTINCT uf) AS ufs,
               round(sum(chars_em_atos)::numeric / nullif(sum(chars_total), 0), 3) AS cobertura_texto
        FROM diarios""",
    "Municípios com ao menos 1 ato": """
        SELECT count(DISTINCT (uf, municipio)) AS municipios FROM atos WHERE municipio IS NOT NULL""",
    "Tempo de processamento por diário (s, sem download)": """
        SELECT round(avg(segundos)::numeric, 2) AS media,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY segundos) AS p50,
               percentile_cont(0.9) WITHIN GROUP (ORDER BY segundos) AS p90,
               percentile_cont(0.99) WITHIN GROUP (ORDER BY segundos) AS p99,
               max(segundos) AS max,
               round((sum(segundos) / nullif(sum(n_paginas), 0))::numeric, 3) AS s_por_pagina
        FROM diarios WHERE grupo NOT LIKE 'sqlite%'""",
    "Tempo de download (s)": """
        SELECT round(avg(seg_download)::numeric, 2) AS media,
               percentile_cont(0.9) WITHIN GROUP (ORDER BY seg_download) AS p90
        FROM edicoes WHERE seg_download IS NOT NULL""",
    "Por segmentador": """
        SELECT segmentador, count(*) AS diarios, sum(n_paginas) AS paginas, sum(n_atos) AS atos,
               count(*) FILTER (WHERE n_atos = 0) AS diarios_sem_ato,
               count(*) FILTER (WHERE paginas_ocr > 0) AS com_ocr
        FROM diarios GROUP BY 1 ORDER BY 2 DESC""",
    "Qualidade dos campos (% dos atos)": """
        SELECT count(*) AS atos,
               round(100.0 * count(*) FILTER (WHERE tipo_ato = 'outro') / count(*), 1) AS tipo_outro,
               round(100.0 * count(*) FILTER (WHERE numero_ato IS NOT NULL) / count(*), 1) AS com_numero,
               round(100.0 * count(*) FILTER (WHERE data_ato IS NOT NULL) / count(*), 1) AS com_data_ato,
               round(100.0 * count(*) FILTER (WHERE ementa IS NOT NULL) / count(*), 1) AS com_ementa,
               round(100.0 * count(*) FILTER (WHERE assinantes <> '[]'::jsonb) / count(*), 1) AS com_assinante,
               round(100.0 * count(*) FILTER (WHERE alertas LIKE '%%nao_ato%%') / count(*), 1) AS nao_ato
        FROM atos""",
    "Tipos de ato mais comuns": """
        SELECT tipo_ato, count(*) AS atos FROM atos GROUP BY 1 ORDER BY 2 DESC LIMIT 20""",
    "Diários por UF": """
        SELECT uf, count(*) AS diarios, sum(n_atos) AS atos FROM diarios GROUP BY 1 ORDER BY 2 DESC""",
    "Diários processados sem nenhum ato": """
        SELECT arquivo_original, nome, n_paginas, chars_total, paginas_ocr, produtor
        FROM diarios WHERE n_atos = 0 ORDER BY chars_total DESC""",
    "Edições com erro": """
        SELECT arquivo, municipio, uf, tentativas, split_part(erro, E'\\n', 1) AS erro
        FROM edicoes WHERE status = 'erro' ORDER BY id""",
    "Rodadas": """
        SELECT id, comando, to_char(inicio, 'YYYY-MM-DD HH24:MI') AS inicio,
               round(extract(epoch FROM fim - inicio)::numeric, 1) AS segundos, resumo::text
        FROM execucoes ORDER BY id""",
}


def tabela(linhas: list[dict]) -> str:
    if not linhas:
        return "_(nenhum)_\n"
    cols = list(linhas[0])
    out = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for r in linhas:
        out.append("| " + " | ".join("" if r[c] is None else str(r[c]).replace("|", "/") for c in cols) + " |")
    return "\n".join(out) + "\n"


def main() -> None:
    with db.conecta() as con:
        print("# Coleta em escala: relatório do lote\n")
        for titulo, sql in CONSULTAS.items():
            print(f"## {titulo}\n")
            print(tabela(con.execute(sql).fetchall()))


if __name__ == "__main__":
    main()
