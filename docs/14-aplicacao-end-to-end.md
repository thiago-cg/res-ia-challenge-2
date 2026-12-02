# 14 — Aplicação funcional End-to-End (Semana 6)

**Data:** 02/12/2026 · **Entrega:** 07/12/2026 · **Natureza:** documento técnico.
Não substitui revisão jurídica nem parecer de advogada(o).

Esta entrega junta numa aplicação só o que as semanas anteriores construíram: interface
(doc [11](11-interface-chatbot.md)), RAG e banco vetorial (docs [04](04-chunking-e-modelo-de-dados.md)
e [05](05-embeddings-e-recuperacao.md)), agentes (docs [12](12-arquitetura-multiagente.md) e
[13](13-relatorio-prototipo-multiagente.md)) e o Agente de Visão (Semana 5). O detalhe de cada
peça está nesses documentos; aqui fica o que liga tudo, como rodar, como monitorar e o que
quebrou quando as peças foram ligadas.

## 1. Componentes obrigatórios

| Componente | Onde está | Como conferir na aplicação no ar |
| --- | --- | --- |
| Interface | `web/ui/` servida pela API em `/app/` | Abrir `http://localhost:8000/app/` |
| Pipeline RAG | `src/retrieve/`, `LegalRAGPipeline` em `src/api/main.py` | Resposta com "Fontes verificadas" e trilha "Recuperação → Resposta" |
| Banco vetorial | pgvector (`device_versions.embedding`) ou Qdrant (`DENSE_BACKEND=qdrant`) | `GET /monitoramento` → `configuracao.dense_backend` |
| Integração com LLM | `src/generate/llm.py` (OpenRouter, local ou mock) | `configuracao.llm_provider`; etapa "Resposta" na trilha |
| Workflow multiagente multimodal | `src/agents/` (Segurança, Visão, Recuperação, Resposta, Verificador, Orquestrador) | Trilha "Como cheguei a esta resposta" abaixo de cada resposta |
| Logs de monitoramento | `src/obs/logging.py`, `src/obs/monitor.py` | Arquivo `LOG_FILE`, `GET /monitoramento`, painel `/app/monitor.html` |
| Tratamento básico de erros | rotas em `src/api/main.py`, `src/api/middleware.py`, agentes | Seção 6 e cenários 5 a 7 da jornada |

## 2. Arquitetura de alto nível

```mermaid
flowchart LR
    U([Usuária]) -->|navegador| UI[Interface web<br/>/app]
    UI -->|POST /chat<br/>POST /chat/imagem| API[API FastAPI<br/>request_id · cabeçalhos · erros]
    API --> ORQ{{Orquestrador}}
    ORQ --> SEG[Segurança]
    SEG -->|foto| VIS[Visão]
    SEG -->|texto| REC[Recuperação]
    VIS --> REC
    REC --> RES[Resposta]
    RES <-->|até 2 tentativas| VER[Verificador]
    SEG -.->|risco imediato: 190/180| UI
    REC --> PG[(PostgreSQL<br/>dispositivos, versões, FTS)]
    REC --> VEC[(Banco vetorial<br/>pgvector ou Qdrant)]
    REC -.->|embedding da consulta| OR[OpenRouter]
    RES -.-> OR
    VIS -.->|foto sem metadados| OR
    API --> MON[Monitor<br/>/monitoramento · monitor.html]
    API --> LOG[Logs JSON<br/>stderr + arquivo]
```

Uma pergunta percorre: interface → `POST /chat` → middleware (gera o `request_id`) →
Segurança (emergência encerra aqui, sem tocar banco nem LLM) → Recuperação (busca lexical no
Postgres + busca vetorial, fusão RRF, hidratação por versão) → Resposta (LLM devolve JSON com
IDs) ⇄ Verificador (confere ID, versão e suporte) → Orquestrador → resposta com fontes e a
trilha dos agentes. A foto entra por `POST /chat/imagem` e passa pela Visão antes da
Recuperação. Ao final, o atendimento vira eventos de log e entra no agregado do monitor.

Implantação com `docker compose`: serviço `db` (Postgres 17 + pgvector), `api` (esta imagem:
API, interface e agentes), e por perfil `qdrant` (`--profile target`) e `worker` do fluxo
durável (`--profile duravel`).

## 3. Stack

| Camada | Tecnologia |
| --- | --- |
| Linguagem e pacotes | Python 3.12, uv |
| API | FastAPI, Uvicorn, Pydantic v2, pydantic-settings |
| Agentes | Orquestrador próprio em `src/agents/`; LangGraph + checkpoint Postgres no fluxo durável (`src/agents/graph.py`) |
| Banco | PostgreSQL 17 com pgvector, FTS em português (`unaccent`, `pg_trgm`) |
| Vetores | pgvector (padrão) ou Qdrant 1.15 |
| Modelos | OpenRouter: chat, embeddings e visão (modelos em `.env`); `mock` para demonstração offline |
| Interface | HTML, CSS e JavaScript sem framework (módulos ES), Leaflet/MapLibre para o mapa |
| Qualidade | pytest, node:test, Ruff, mypy, GitHub Actions |
| Implantação | Docker, Docker Compose |

Os modelos das execuções reais estão registrados nas entregas anteriores
([13](13-relatorio-prototipo-multiagente.md) e [benchmark](reviews/benchmark-consolidado.md)).
Na aplicação no ar, `GET /monitoramento` mostra os provedores ativos, sem chaves.

## 4. Como executar

### 4.1 Offline, sem chave de API (demonstração e CI)

Postgres real, busca lexical real, agentes, interface e monitoramento reais; LLM e leitura de
foto simulados. A perna vetorial fica desligada nesse modo: sem modelo de embeddings, vetores
falsos só trariam ruído para a fusão.

```bash
uv sync --extra dev
docker compose up -d db
uv run python scripts/preparar_demo_offline.py         # migrações + súmulas do STJ (+ data/processed/*.jsonl)
uv run uvicorn src.api.offline:app --no-access-log     # http://localhost:8000/app/
```

`EMBEDDING_PROVIDER` continua recusando `mock`: o modo offline só existe por esse módulo,
para que nenhuma implantação suba com vetores falsos por engano de configuração.

### 4.2 Real, com OpenRouter

```bash
cp .env.example .env            # preencher OPENROUTER_API_KEY e trocar os provedores:
                                # LLM_PROVIDER=openrouter, EMBEDDING_PROVIDER=openrouter
                                # (DENSE_BACKEND=qdrant para o perfil do benchmark)
docker compose up -d db         # ou --profile target para incluir o Qdrant
uv run python scripts/apply_migrations.py
uv run python -m src.ingest.run --priority P0                   # baixa e carrega as leis
uv run python -m src.index.run --path fallback                  # ou --path qdrant-dense
uv run uvicorn src.api.main:app --no-access-log
```

### 4.3 Implantação com Docker Compose

```bash
cp .env.example .env            # mesmas variáveis da 4.2; defina MONITOR_TOKEN
docker compose up -d --build    # db + api; a api espera o banco e aplica as migrações
docker compose exec api python -m src.ingest.run --priority P0
docker compose exec api python -m src.index.run --path fallback
```

| Endereço | O que é |
| --- | --- |
| `http://localhost:8000/app/` | Interface |
| `http://localhost:8000/app/monitor.html` | Painel de monitoramento |
| `http://localhost:8000/docs` | OpenAPI da API |
| `GET /health` | Banco, Qdrant (`nao_usado` quando o caminho não usa) e capacidades |

A imagem roda como usuário sem privilégio, tem `HEALTHCHECK` no `/health` e grava o log em
`/app/logs` (volume `applogs`). Variáveis obrigatórias para o modo real: `DATABASE_URL`
(o compose já define), `OPENROUTER_API_KEY`, `LLM_PROVIDER`, `EMBEDDING_PROVIDER`;
recomendadas: `MONITOR_TOKEN`, `LOG_RETENTION_DAYS`. A lista completa está no README.

## 5. Monitoramento e logs

Cada atendimento produz, no mesmo logger JSON do projeto:

- `agente.etapa`: uma linha por passagem entre agentes (`agent`, `to`, `kind`, `decision`,
  `elapsed_ms`, `step`);
- `atendimento.concluido`: rota, desfecho (`resposta`, `emergencia` ou `abstencao:<motivo>`),
  agentes percorridos, número de citações e duração;
- `atendimento.erro`: falhas tratadas ou não (`route`, `error_type`);
- `http.access`: método, caminho, status e duração de toda requisição.

Todas carregam o `request_id`, o mesmo devolvido no cabeçalho `X-Request-ID`. Amostra real:
[`evidencias/semana-6/log-amostra.jsonl`](evidencias/semana-6/log-amostra.jsonl).

| Onde ver | Como |
| --- | --- |
| Terminal / `docker compose logs api` | stderr, uma linha JSON por evento |
| Arquivo | `LOG_FILE=logs/zelia.jsonl`: gira à meia-noite e guarda `LOG_RETENTION_DAYS` arquivos (`0` não grava) |
| `GET /monitoramento` | Atendimentos, desfechos, p50/p95 por rota e por agente, falhas, últimos 30 atendimentos e componentes ativos |
| `/app/monitor.html` | O mesmo, em painel que atualiza a cada 3 s |

Privacidade: nada disso recebe texto da usuária. As decisões dos agentes são frases fixas
geradas pelo código; o filtro de `log_event` descarta campos de conteúdo e passa o resto por
`redact_pii`. `LOG_FILE` e `LOG_RETENTION_DAYS` são lidos do ambiente do processo (no Docker,
do `.env` via `env_file`; com `uv run`, exporte-os). Com `MONITOR_TOKEN` definido,
`/monitoramento` exige o cabeçalho `X-Monitor-Token`.

## 6. Tratamento de erros

| Situação | O que a usuária recebe | Verificado em |
| --- | --- | --- |
| LLM fora do ar | Abstenção `llm_indisponivel` com os dispositivos encontrados, sem texto inventado | teste `test_llm_fora_do_ar_vira_abstencao_monitorada` |
| Banco fora do ar | `/health` `degraded`; chat responde abstenção `falha_na_recuperacao`; emergência continua funcionando; volta sozinho quando o banco volta | Postgres parado com a aplicação no ar (02/12/2026) |
| Pipeline não monta (chave ou modelo ausente) | Abstenção `servico_indisponivel` | teste `test_servico_indisponivel_responde_sem_inventar` e réplica da imagem sem provedor |
| Pergunta fora da base | Abstenção na Recuperação, sem citação | cenário 5 da jornada |
| Foto inválida | 413, 415 ou 422 com o motivo; nenhum agente roda | cenário 6 da jornada |
| Foto ilegível ou de lesão | Pedido de nova foto ou orientação de saúde/delegacia | Semana 5, `scripts/demo_visao.py` |
| Fonte inexistente | 404 com a orientação de conferir ID, versão ou data | cenário 7 da jornada |
| Falha inesperada | 500 com mensagem genérica, `X-Request-ID` e registro em `atendimento.erro` | teste `test_falha_inesperada_vira_500_controlado_e_conta_erro` |
| Risco imediato | Bloco 190/180/100/197 antes de qualquer busca | cenário 4 da jornada |

## 7. Demonstração

`scripts/demo_e2e.py` percorre a aplicação no ar pela API HTTP, como a interface faz, e grava
um relatório em Markdown. Funciona contra qualquer servidor (offline, local real ou implantado):

```bash
uv run python scripts/demo_e2e.py --base-url http://localhost:8000 --saida evidencias-e2e.md
```

Cenários: saúde, pergunta por texto, foto de documento, emergência, pergunta fora da base,
foto inválida, fonte inexistente, consulta à fonte oficial citada e monitoramento.

Execução de 02/12/2026 no modo offline: 9/9 cenários com o comportamento esperado
([relatório](evidencias/semana-6/jornada-offline.md)). A base dessa execução tinha 19
dispositivos: as duas súmulas da semente e artigos 5º, 22 e 24-A da Lei Maria da Penha
transcritos do Planalto e conferidos com o texto consolidado da Câmara (a rede do ambiente de
teste bloqueia o download direto). As respostas desse modo são do LLM simulado; a qualidade
das respostas reais está medida no [benchmark](reviews/benchmark-consolidado.md).

| Captura | O que mostra |
| --- | --- |
| [01](evidencias/semana-6/01-abertura.png) | Abertura, serviço conectado |
| [02](evidencias/semana-6/02-resposta-texto-trilha.png) | Pergunta por texto: fontes do art. 22 e a trilha dos cinco agentes com o tempo de cada um |
| [03](evidencias/semana-6/03-resposta-foto-trilha.png) | Foto da decisão fictícia: "O que entendi da foto", CPF ocultado, trilha com a Visão |
| [04](evidencias/semana-6/04-emergencia.png) | "socorro, ele está aqui": só a Segurança atua |
| [05](evidencias/semana-6/05-abstencao.png) | Pergunta fora da base: abstenção |
| [06](evidencias/semana-6/06-monitoramento.png) | Painel de monitoramento depois da jornada |

## 8. Testes

| Suíte | Resultado em 02/12/2026 |
| --- | --- |
| Python, unidade (`pytest -m "not integration"`) | 1.242 aprovados |
| JavaScript (`node --test tests/js/*.test.mjs`) | 47 aprovados |
| Integração com Postgres real (`pytest -m integration`) | 78 aprovados, 6 pulados (sem chave do OpenRouter, sem Qdrant, sem GPU, banco não vazio) |
| End-to-End da aplicação (`tests/integration/test_e2e_aplicacao.py`) | 7 aprovados, incluídos acima |
| Ruff (lint e formato) e mypy | sem apontamentos |

Novos nesta semana: monitoramento, sink de log, rótulos de rota, `/health` com Qdrant fora do
caminho, correlação do `request_id`, trilha na interface, risco ("socorro", agressor presente)
e o E2E da aplicação integrada, que roda no job `integration` do CI.

## 9. O que quebrou ao integrar

Cada peça tinha testes próprios; estes defeitos só apareceram com tudo ligado.

| Defeito | Efeito | Correção |
| --- | --- | --- |
| A interface ativava o fluxo durável sempre que `/api/v1` respondia, sem olhar `capabilities.durable` | Com a configuração padrão (sem worker), toda mensagem do navegador falhava | A interface só usa `/api/v1` quando o `/health` anuncia |
| `/api/v1` recebia conexão com `dict_row`; `autenticar()` lê `row[0]` | Todo `/api/v1` autenticado dava 500 (`KeyError: 0`); os testes antigos abriam a própria conexão e não pegavam | Conexão em tuplas para essas rotas; teste E2E com a fábrica do servidor |
| `/health` ficava `degraded` sem Qdrant mesmo com `DENSE_BACKEND=pgvector` | Alarme falso no monitoramento | Qdrant aparece como `nao_usado` fora do caminho configurado |
| `redact_pii` confundia trechos do `request_id` com CEP, telefone ou CPF | 15% das linhas de log não batiam com o `X-Request-ID` | IDs gerados pelo servidor passam intactos; os vindos do cliente seguem redigidos |
| Com o LLM real, o motivo da abstenção vinha em texto livre do modelo e virava rótulo no monitor e campo de log | Uma linha nova no painel por abstenção; o texto do modelo pode parafrasear a pergunta | Só códigos do sistema entram no monitoramento; texto livre vira `motivo_do_modelo` |
| Com o LLM real, o texto da resposta às vezes trazia IDs como "(lmp/art1/cpt)" | Código interno no meio da orientação à usuária | Prompt v3 pede o nome do dispositivo; a montagem da resposta remove IDs conhecidos que ainda escapem |
| Classificador de risco não reconhecia "socorro, ele está aqui" (achado da Semana 5) | Pedido de ajuda seguia para a busca | Categoria `pedido_de_socorro`; 20/20 emergências e 0/130 falsos positivos no conjunto de 150 perguntas |

## 10. Limitações e próximos passos

| Limitação | Próximo passo |
| --- | --- |
| A jornada desta semana rodou no modo offline; o ambiente de teste não alcança o OpenRouter nem o Planalto | Rodar `demo_e2e.py` contra a aplicação real (4.2) e anexar o relatório e as capturas |
| A imagem Docker não foi construída neste ambiente (registro de imagens bloqueado); os passos foram reproduzidos fora do contêiner, com migração, `/health`, interface e log em arquivo funcionando | `docker compose up -d --build` numa máquina da equipe |
| O agregado de `/monitoramento` vive na memória do processo: reinício zera, e vários workers do Uvicorn têm contadores separados | Para mais de um processo, exportar as métricas (Prometheus/OpenTelemetry) |
| O fluxo durável (`/api/v1` + worker) continua desligado por padrão e não tem modo offline | Validar com `MULTIAGENT_ENABLED=true` e provedores reais |
| Latência: na jornada real de 02/12/2026 cada resposta levou de 11 a 18 s, quase tudo no agente Resposta (p50 de 16,9 s no painel); o benchmark já media p95 de 68 s, contra meta de 8 s | Testar um modelo de geração mais rápido ou com menos raciocínio, medindo junto cobertura de citações e groundedness (ainda não há comparação limpa entre modelos de geração) |
| Sem revisão jurídica humana | Submeter prompt, textos e respostas à revisão |
