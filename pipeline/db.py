"""Banco Postgres da coleta em escala.

Conexão: variável de ambiente DIARIOS_DSN (padrão: postgresql://postgres@localhost/diarios).

Tabelas:
  edicoes    fila de coleta: uma linha por edição descoberta (URL única). O campo `status`
             é o que torna a coleta incremental: `processado` não é refeito, a menos que
             se peça (--reprocessar ou --desatualizados, que compara `versao_extrator`).
  cursores   até que data cada território já foi consultado (descoberta por município).
  dias_coletados  dias já consultados por inteiro na descoberta de todos os municípios.
  diarios    metadados do PDF processado (1:1 com edicoes processadas).
  atos       uma linha por ato, mesmo esquema do SQLite do protótipo (assinantes em jsonb).
  execucoes  log de cada rodada (início, fim, parâmetros, contagens).
  workers    um registro por processo de lote (local ou remoto), com heartbeat.
  tokens_api tokens das máquinas remotas (só o hash).
"""

from __future__ import annotations

import os

import psycopg
from psycopg.rows import dict_row

DSN = os.environ.get("DIARIOS_DSN", "postgresql://postgres@localhost/diarios")

COLUNAS_ATO = [
    "id_ato", "arquivo_original", "data_publicacao", "edicao", "ind_extra", "esfera", "poder", "uf",
    "municipio", "ente_consolidado", "orgao", "tipo_ato", "subtipo_ato", "rotulo_original", "numero_ato",
    "data_ato", "ementa", "texto_ato", "pagina_inicial", "pagina_final", "assinantes", "numero_processo",
    "entidade_cabecalho", "publicado_por", "codigo_identificador", "segmentador", "alertas", "n_chars",
]

DDL = """
CREATE TABLE IF NOT EXISTS edicoes (
  id              bigserial PRIMARY KEY,
  fonte           text NOT NULL,              -- querido_diario | repo | ...
  url             text NOT NULL UNIQUE,
  territory_id    text,                       -- código IBGE (7 dígitos) quando municipal
  uf              text,
  municipio       text,
  esfera          text NOT NULL DEFAULT 'municipal',
  data_publicacao date,
  edicao          text,
  ind_extra       smallint NOT NULL DEFAULT 0,
  arquivo         text NOT NULL UNIQUE,       -- nome local do PDF = arquivo_original nos atos
  status          text NOT NULL DEFAULT 'pendente'
                  CHECK (status IN ('pendente', 'processando', 'processado', 'erro', 'fora_escopo')),
  tentativas      int NOT NULL DEFAULT 0,
  erro            text,
  versao_extrator text,
  bytes           bigint,
  sha256          text,                       -- do PDF na última coleta (o PDF em si não é guardado)
  seg_download    real,
  seg_processo    real,
  descoberto_em   timestamptz NOT NULL DEFAULT now(),
  atualizado_em   timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE edicoes ADD COLUMN IF NOT EXISTS origem_mudou boolean NOT NULL DEFAULT false;
-- processamento distribuído: quem pegou a edição e até quando vale a reserva (lease)
ALTER TABLE edicoes ADD COLUMN IF NOT EXISTS worker text;
ALTER TABLE edicoes ADD COLUMN IF NOT EXISTS lease_ate timestamptz;
ALTER TABLE edicoes ADD COLUMN IF NOT EXISTS processado_em timestamptz;
CREATE INDEX IF NOT EXISTS ix_edicoes_proc_em ON edicoes(processado_em);

-- tokens das máquinas que processam pela API do coordenador (pipeline.coordenador);
-- guarda só o sha256 do token
CREATE TABLE IF NOT EXISTS tokens_api (
  nome       text PRIMARY KEY,
  sha256     text NOT NULL UNIQUE,
  criado_em  timestamptz NOT NULL DEFAULT now(),
  revogado_em timestamptz,
  usado_em   timestamptz
);

CREATE TABLE IF NOT EXISTS workers (
  id           text PRIMARY KEY,               -- host:pid do processo principal do lote
  host         text NOT NULL,
  processos    int NOT NULL,
  versao       text,
  iniciado_em  timestamptz NOT NULL DEFAULT now(),
  visto_em     timestamptz NOT NULL DEFAULT now(),
  encerrado_em timestamptz
);
CREATE INDEX IF NOT EXISTS ix_edicoes_status ON edicoes(status);
CREATE INDEX IF NOT EXISTS ix_edicoes_terr ON edicoes(territory_id, data_publicacao);

CREATE TABLE IF NOT EXISTS cursores (
  fonte         text NOT NULL,
  territory_id  text NOT NULL,
  ate           date NOT NULL,
  atualizado_em timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (fonte, territory_id)
);

CREATE TABLE IF NOT EXISTS dias_coletados (
  fonte        text NOT NULL,
  dia          date NOT NULL,
  n_edicoes    int,
  concluido_em timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (fonte, dia)
);

CREATE TABLE IF NOT EXISTS diarios (
  edicao_id bigint PRIMARY KEY REFERENCES edicoes(id) ON DELETE CASCADE,
  arquivo_original text UNIQUE, grupo text, nome text, data_publicacao date, edicao text,
  ind_extra smallint, esfera text, uf text, municipio text, ente_consolidado text, url_origem text,
  n_paginas int, paginas_multicoluna int, paginas_ocr int, n_bookmarks int,
  produtor text, segmentador text, n_atos int, chars_total bigint, chars_em_atos bigint,
  segundos real, versao_extrator text, processado_em timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS atos (
  id_ato text PRIMARY KEY,
  edicao_id bigint NOT NULL REFERENCES edicoes(id) ON DELETE CASCADE,
  arquivo_original text NOT NULL, data_publicacao date, edicao text, ind_extra smallint,
  esfera text, poder text, uf text, municipio text, ente_consolidado text, orgao text,
  tipo_ato text, subtipo_ato text, rotulo_original text, numero_ato text, data_ato date,
  ementa text, texto_ato text, pagina_inicial int, pagina_final int, assinantes jsonb,
  numero_processo text, entidade_cabecalho text, publicado_por text, codigo_identificador text,
  segmentador text, alertas text, n_chars int
);
CREATE INDEX IF NOT EXISTS ix_atos_edicao ON atos(edicao_id);
CREATE INDEX IF NOT EXISTS ix_atos_tipo ON atos(tipo_ato);
CREATE INDEX IF NOT EXISTS ix_atos_mun ON atos(uf, municipio);
CREATE INDEX IF NOT EXISTS ix_atos_data ON atos(data_publicacao);

CREATE TABLE IF NOT EXISTS execucoes (
  id          bigserial PRIMARY KEY,
  comando     text NOT NULL,
  parametros  jsonb,
  inicio      timestamptz NOT NULL DEFAULT now(),
  fim         timestamptz,
  resumo      jsonb
);
"""


def conecta(autocommit: bool = False) -> psycopg.Connection:
    return psycopg.connect(DSN, autocommit=autocommit, row_factory=dict_row)


def cria_esquema() -> None:
    with conecta(autocommit=True) as con:
        con.execute(DDL)


def abre_execucao(con, comando: str, parametros: dict) -> int:
    from psycopg.types.json import Jsonb
    return con.execute("INSERT INTO execucoes (comando, parametros) VALUES (%s, %s) RETURNING id",
                       (comando, Jsonb(parametros))).fetchone()["id"]


def fecha_execucao(con, id_exec: int, resumo: dict) -> None:
    from psycopg.types.json import Jsonb
    con.execute("UPDATE execucoes SET fim = now(), resumo = %s WHERE id = %s", (Jsonb(resumo), id_exec))
