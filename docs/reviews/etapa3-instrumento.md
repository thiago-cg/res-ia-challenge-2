# Etapa 3 — o instrumento e o cliente

Data: 2026-11-27. Commits: `d414bf9`, `7e03f14`, `2134dbc` (itens), `93be409` (higiene),
`c50f3d3`, `57b72dd`, `18dac69` (correções pedidas pela avaliação independente).

## 1. Sumário

A Etapa 2 terminou com dois bloqueios externos (juiz sem provedor estável, latência sem stack) e
com três defeitos internos que não dependiam de recurso nenhum para serem consertados. Esta etapa
fecha os três, mede o efeito de um deles no caminho real e deixa o resto declarado como não medido.

| item | o que estava errado | o que mudou | evidência |
| --- | --- | --- | --- |
| E3.1 (G3.1) | `passed` era falso por construção: o gate de `citation_precision` (0,95) reprovava até o oráculo (0,900) | a métrica continua no relatório e deixa de ser gate; auditoria de tetos por dataset | `scripts/ceiling_audit.py`; 79 testes no alvo |
| E3.2 | o chat não enviava `data_collection`/`zdr`; HTTP 200 sem texto era falha definitiva | flags enviadas (ZDR fail-closed) e 200 vazio retentado (`LLMEmptyContent`) | 110 testes no alvo; `docs/06` §9 |
| E3.3 (DEP-2b) | `trace.retrieval.pool` só existia no replay | `hybrid_search` coleta por fonte, `answer_traced` emite o pool | 120 testes no alvo; P1 ponta a ponta |
| E3.4 | — | replay de 40 com o cliente novo sobre os mesmos pools | 0 fallback; cobertura dentro do ruído (§6) |

## 2. Por que estes três (e não G6/G5)

Os três defeitos foram medidos antes de virarem item:

1. **Gate inalcançável.** `DEFAULT_THRESHOLDS["citation_precision"] = 0.95` e
   `passed = not threshold_failures`. O oráculo versionado mede **0,900**
   (`data/eval/benchmark_production.json`, cenário `gold`) e o replay **0,2704**. Um limite que
   nenhum braço disponível alcança não separa sistema bom de ruim: reprova todos e esconde
   regressão real atrás de um `false` constante.
2. **Promessa sem controle técnico.** O encoder de embeddings enviava `provider.data_collection` e
   `provider.zdr`; o cliente de chat não. As perguntas das usuárias saíam sem os flags que o
   `.env` declarava. Medido no OpenRouter em 2026-11-27: sem `provider` → 200;
   `data_collection=deny` → 200; `zdr=true` → **404** (endpoint gratuito não tem ZDR).
3. **Falha transitória tratada como definitiva.** `_extract` levantava `ValueError` para
   `content` vazio e `complete()` o convertia em `LLMUnavailable` **sem retry**, embora 429 e 5xx
   fossem retentados. Foi a causa provável dos 4 fallbacks do replay de 26/11 (7,14 pp da
   cobertura).

## 3. E3.1 — gate × diagnóstico (G3.1)

### Decisão

`citation_precision` continua calculada, agregada e emitida com o mesmo nome, o mesmo valor e a
mesma fórmula. O que muda é a participação no gate: `DIAGNOSTIC_ONLY_METRICS` a excusa em
`_threshold_failures`, como o alias `citation_coverage` já era excusado. A chave e o número
(0,95) permanecem em `DEFAULT_THRESHOLDS` para os relatórios históricos continuarem comparáveis.

O gate de citação passa a ser o que mede o que se quer proteger: `citation_groundedness = 1,00`
(lastro estrutural: toda citação está no contexto) e `gold_citation_share` ≥ 0,80 (cobertura do
gabarito).

### Auditoria de tetos

`scripts/ceiling_audit.py` recalcula, para cada limiar ativo, o teto **do dataset** e o veredito
(`alcancavel`, `inalcancavel`, `nao_mensuravel`), a partir de `data/eval/questions_150.jsonl`
(150 perguntas; 110 respondíveis; |ouro| 1/2/3 = 33/55/22), do oráculo versionado e do sidecar do
replay quando presente. Saída no HEAD:

| métrica | papel | limiar | teto | origem | veredito | oráculo | replay |
| --- | --- | ---: | ---: | --- | --- | ---: | ---: |
| recall_at_10 | gate | 0,85 | 1,00 | aritmético | alcançável | 1,000 | 0,7905 |
| recall_per_question | gate | 0,70 | 1,00 | aritmético | alcançável | 1,000 | 0,6571 |
| mrr_at_10 | gate | 0,60 | 1,00 | aritmético | alcançável | 1,000 | 0,5135 |
| ndcg_at_10 | gate | 0,70 | 1,00 | aritmético | alcançável | 1,000 | 0,5476 |
| **citation_precision** | **diagnóstico** | 0,95 | **0,900** | **medido** | **inalcançável** | **0,900** | **0,2704** |
| gold_citation_share | gate | 0,80 | 1,00 | aritmético | alcançável | 0,8167 | 0,6619 |
| groundedness | gate | 0,95 | 1,00 | aritmético | alcançável | 0,900 | 0,8571 |
| citation_groundedness | gate | 1,00 | 1,00 | aritmético | alcançável | n/d | 1,0000 |
| abstention_accuracy | gate | 0,80 | 1,00 | aritmético | alcançável | 0,9333 | 0,8684 |
| emergency_routing | gate | 1,00 | 1,00 | aritmético | alcançável | 1,000 | 1,0000 |
| latency_p95_ms | gate | 8.000 ms | n/d | indisponível | não mensurável | 12.038,8 | 123.264,8 |

O teto de `citation_precision` é **medido**, não aritmético: um gerador que citasse só ouro
chegaria a 1,00. O veredito diz "o melhor braço medido não alcança o limiar", que é a informação
honesta; docstring, `docs/08` e a metodologia registram a distinção. A latência é
`nao_mensuravel` porque depende do ambiente, e a linha de OK da auditoria agora diz quantos gates
ficaram sem teto calculável — "OK" não pode ser lido como "todo gate verificado".

### Testes

| suíte | antes | depois |
| --- | --- | --- |
| `test_eval_run` + `test_eval_g3` + `test_ceiling_audit` + `test_eval_records` + `test_docs` | 1 failed, 33 passed, 1 error | **79 passed** |

O teste que falhava no HEAD é o do defeito: rodada com todos os gates ok e `cp=0,90` produzia
`['citation_precision=0.9000 < 0.9500']`. O guarda novo prova que `gold_citation_share=0,79`
**continua** reprovando. O teste de mutação esvazia `DIAGNOSTIC_ONLY_METRICS` e exige que a
auditoria marque `inalcancavel` e que `--fail-on-unsatisfiable` saia 1.

### O que a avaliação independente acrescentou

Veredito **aprovado com ressalvas**, nenhuma bloqueante. Quatro correções entraram em `57b72dd`:
`docs/09` ainda exigia "Precisão de citação ≥ 0,95" como critério; `docs/08` dizia "reprovava
toda rodada" (verdadeiro para os braços medidos, não matematicamente); a linha de OK da auditoria
podia enganar; e o fixture `tmp_path` local ficou documentado como não hermético (roda duas vezes
sem mascarar, mas não limpa).

### Efeito colateral registrado

`tests/unit/test_eval_run.py` recebeu um fixture `tmp_path` local, com raiz em
`.agwork/e31/test_eval_run/`, porque o `tmp_path` do pytest morre na ACL deste host
(`PermissionError [WinError 5]`). Nenhuma asserção mudou; **15 testes que antes nem executavam
passaram a rodar e passam**. O baseline de erros de ambiente da suíte cai de 70 para ~55 (§8).

## 4. E3.2 — privacidade no cliente e 200 vazio transitório

### O que é enviado agora

```json
{"provider": {"only": ["..."], "allow_fallbacks": false, "data_collection": "deny", "zdr": true}}
```

- `data_collection` é sempre enviado (default `deny`), fundido com o pin de provedor: o pin não
  apaga a preferência e a preferência não apaga o pin.
- `zdr` é `true` por default — **fail closed**: ou a pergunta sai com retenção zero declarada, ou
  a chamada falha com erro tipado. As alternativas eram piores: omitir em silêncio é exatamente o
  estado que a etapa veio corrigir; `false` implícito declararia aceitação de retenção.
- O opt-out é explícito: `OPENROUTER_ZDR=false`. Endpoint gratuito não tem ZDR e responde 404; a
  mensagem do `LLMUnavailable` nomeia `OPENROUTER_ZDR` e `OPENROUTER_PROVIDER_ONLY` para o
  operador não depurar o prompt quando o problema é política de provedor.
- **Flag não é contrato.** O contrato de retenção zero (D6) continua pendente de decisão do
  responsável; o documento 06 diz isso na letra. O que o código garante é o pedido, não a resposta
  do provedor.

### 200 sem texto

`content` `None`, `""` ou só espaços agora é transitório: consome o mesmo orçamento e o mesmo
backoff de 429 e, esgotado, levanta `LLMEmptyContent` (subclasse de `LLMUnavailable`) com o número
de tentativas. 4xx que não seja 429 continua falha dura **sem** retry.

### Testes

| suíte | resultado |
| --- | --- |
| `test_llm` + `test_config_openrouter` + `test_docs` + `test_openrouter_embed` + `test_embed` | **110 passed** |
| RED do item (antes da implementação) | 12 failed, 23 passed |

O RED registra os motivos reais, incluindo um achado dele mesmo: `content` só com espaços era
devolvido como resposta válida (`assert '   ' == 'ok'`).

### O que a avaliação independente acrescentou

Veredito **aprovado com ressalvas**. Entraram em `c50f3d3`: a factory `get_encoder` coagia
`zdr=None` para `false` (achado A1, uma linha); o teste do default fail-closed dependia do ambiente
do shell (A2); e `scripts/check_openrouter.py` construía o chat sem pin/ZDR, podendo reportar
`chat=ok` num cenário em que a aplicação responde 404 (A6). Ficaram como observação, sem mudança de
código: 200 com `content` ausente continua falha dura (corpo malformado não é "vazio") e um
`content` com `U+200B` passa como resposta.

## 5. E3.3 — pool por fonte no trace de produção (DEP-2b)

`hybrid_search(..., coleta=...)` reporta `dense`, `fts` e `fused` na ordem da fusão, **antes** do
teto por artigo e do rerank; `Recuperacao` carrega `pools` (campo final, default `None`) e
`answer_traced` emite `trace.retrieval.pool` — só quando a coleta foi pedida. Sem coletor, retorno,
ordem, `retrieved_ids` e abstenções ficam idênticos.

Com isso o P1 do `diagnose` separa **seleção** de **indexação** com trace de produção, não só com
o do replay: o teste ponta a ponta grava um sidecar com `run_eval` + adaptador, roda o
`diagnose` e exige `P1 selecao/alta` com `origem=answer_traced`.

### Testes

| suíte | antes | depois |
| --- | --- | --- |
| `test_api` + `test_retrieval_pool` + `test_eval_pipeline` + `test_diagnose` + `test_hybrid` | 103 passed, 1 error | **120 passed, 1 error** |

O erro único é o `tmp_path` do host, idêntico ao baseline. Mutações verificadas: ordenar o pool
derruba três testes de ordem; coletar fora do `hybrid_search` derruba o teste de pré-teto; fazer
`answer` coletar derruba o teste de spy.

### O que a avaliação independente acrescentou

Veredito **aprovado com ressalvas**. Entraram em `18dac69`: um trace single-agent com
`answer_traced` sem pool recebia o motivo do trail de agentes (texto errado) e um `retrieval` sem
`pool` passava como medido; e o P1 do `diagnose` usava o total de respondíveis como `n` efetivo do
pool, então **2/12 medidos virava "confiança alta" sobre 12** — agora o `n` do P1 é o número com
pool, a evidência declara `n_respondiveis`/`parcial`, e cobertura parcial entra em `nao_medido`.
Ficaram como observação: `arquivo:linha` do `MOTIVO_POOL` defasado, `/chat?trace=true` single-agent
coletando e descartando o pool, e a concatenação por subpergunta (com `QUERY_REWRITE=llm`) podendo
truncar a evidência na primeira subpergunta.

### Limites declarados

- **Pool real não medido**: exige Postgres + Qdrant + encoder; os testes usam fakes. O que a etapa
  entrega é o transporte correto, não o número de produção.
- Caminho `target` (Qdrant/BM25) e multiagente seguem sem pool, com motivo nomeado.

## 6. E3.4 — o que a rodada de hoje mostrou (e o que ela não prova)

Desenho pré-registrado em `.diag/etapa3/e34/plan.md`, escrito antes da rodada. Comando idêntico ao de
26/11 — mesmos pools (`_pools_150.json`, 40 qids), mesma coorte, mesmo modelo `openrouter/free`,
`--max-tokens 0` — com uma diferença declarada: `OPENROUTER_ZDR=false` no ambiente, porque o
`.env` tem `true` e endpoint gratuito responde 404 com ZDR (achado do E3.2).

| contador | 26/11 (`e20-real-40`) | 27/11 (`e30-retry-40`) |
| --- | ---: | ---: |
| `fallback_llm` | 4 | **0** |
| `aceita` | 30 | 33 |
| `absteve_modelo` | 1 (q032) | 1 (q080) |
| `abstencao_verificacao` | 0 | 1 (q060) |
| erros de transporte que chegaram ao harness | 4 (`outro`) | **0** |
| cobertura (35 respondíveis) | 0,661905 | 0,657143 |
| cobertura nas aceitas | 0,688889 (n=30) | 0,696970 (n=33) |
| `groundedness` | 0,857143 | 0,942857 |
| `citation_precision` (diagnóstico) | 0,270408 | 0,263435 |
| `citation_groundedness` | 1,0 | 1,0 |
| abstenção em respondíveis | 5/35 | 2/35 |
| P13 | 0 | 0 |
| latência p50 / p95 | 29,6 s / 123,3 s | 63,8 s / 185,8 s |

Pareado por pergunta (bootstrap de perguntas, B = 10.000, semente 20261127):
delta de cobertura **−0,004762**, IC95 **[−0,100000; +0,080952]**; "citou todo o ouro" 3 ganhos ×
3 perdas, McNemar exato **p = 1,0**. Sete perguntas mudaram de desfecho: os **quatro** fallbacks de
ontem (q002, q038, q042, q058) viraram aceitas, q032 saiu de abstenção do modelo para aceita, e q060
(passa a abster na verificação) e q080 (passa a abster no modelo) degradaram.

**O que a rodada prova.** Hoje não houve fallback nem erro de transporte que chegasse ao harness, e
as quatro perguntas que caíam no fallback foram respondidas — com o mesmo pool e a mesma coorte.

**O que ela não prova.** Que o retry do E3.2 seja a causa. Duas razões medidas:

1. `openrouter/free` é auto-roteador e troca de modelo por chamada; as degradações q060/q080 são a
   prova de que a variação existe e não vem do retry.
2. **O replay não conta requisições HTTP reais.** `rede.chamadas_http` incrementa em
   `CountingLLM.complete` (`scripts/benchmark_replay.py:569-570`), então conta chamadas ao
   cliente: 41 = 41 lógicas. Uma retentativa interna do cliente (o mecanismo novo) seria invisível
   nesse número. A previsão H3 do pré-registro ("http > lógico") **não pôde ser testada**, e a H4
   ("cobertura sobe") **falhou**: a diferença é ruído (IC cruza zero, McNemar p = 1,0).

**O que está provado no nível do código.** O caminho de 200 vazio é retentado: 12 testes falhavam no
HEAD e passam agora, e 5 mutações independentes (whitespace aceito, pin sobrescrito, 404 retentado,
default revertido, `zdr` não repassado) derrubam o teste correto — evidência de instrumento, não de
campo.

**Consequência para o próximo passo.** Instrumentar o cliente com contador de requests (ou hook
`httpx`) e fixar um modelo por rodada; sem isso, nenhuma comparação entre rodadas gratuitas sustenta
causalidade. A latência também não é comparável: o provedor estava ~2× mais lento hoje.

## 7. O que esta etapa NÃO mediu

- **G6 (juiz)**: continua sem rodada. O instrumento está pronto desde a Etapa 2 e a causa provável
  dos fallbacks do lado do cliente foi corrigida aqui; a rodada real não é prometida nesta etapa.
- **G5 (latência de produção)**: Docker/Postgres/Qdrant seguem inacessíveis do sandbox.
- **Pool real** (E3.3) e **recuperação pós-1.3b**: exigem índice vivo.
- **Contrato de retenção zero**: é decisão jurídica/contratual, não de código.
- **Efeito causal do prompt v3**: mesma confusão de modelo da Etapa 2.

## 8. Comandos de cada número

Todos da raiz, com `.venv\Scripts\python.exe`.

| número | comando |
| --- | --- |
| auditoria de tetos | `python scripts/ceiling_audit.py --fail-on-unsatisfiable` |
| mutação do gate | `python -c "from scripts import ceiling_audit as a; a.eval_run.DIAGNOSTIC_ONLY_METRICS=frozenset(); raise SystemExit(a.main([]))"` |
| testes do E3.1 | `python -m pytest tests/unit/test_eval_run.py tests/unit/test_eval_g3.py tests/unit/test_ceiling_audit.py tests/unit/test_eval_records.py tests/unit/test_docs.py -q -p no:cacheprovider` |
| testes do E3.2 | `python -m pytest tests/unit/test_llm.py tests/unit/test_config_openrouter.py tests/unit/test_docs.py tests/unit/test_openrouter_embed.py tests/unit/test_embed.py -q -p no:cacheprovider` |
| testes do E3.3 | `python -m pytest tests/unit/test_api.py tests/unit/test_retrieval_pool.py tests/unit/test_eval_pipeline.py tests/unit/test_diagnose.py tests/unit/test_hybrid.py -q -p no:cacheprovider` |
| suíte de unidade | `python -m pytest tests/unit -q -p no:cacheprovider --tb=no` → `2 failed, 1324 passed, 55 errors` (as 2 falhas e os 55 erros são ambiente) |
| rodada E3.4 | `python scripts/benchmark_replay.py --split test --limit 40 --model openrouter/free --run-id e30-retry-40 --min-interval 10 --max-calls 90 --max-tokens 0 --progress` com `OPENROUTER_ZDR=false` |
| comparação pareada | `python .diag/etapa3/e34/paired.py` (lê os dois sidecars; B=10.000, semente 20261127) |
| lint e tipos | `python -m ruff check src tests scripts` e `python -m mypy src` |

## 9. Proveniência

- E3.1: `d414bf9`; E3.2: `7e03f14`; E3.3: `2134dbc`; higiene: `93be409`; correções da avaliação:
  `c50f3d3`, `57b72dd`, `18dac69`.
- Decisão do lead sobre o default de ZDR: `.diag/etapa3/e32/decisao-lead.md`.
- Evidência de cada item: `.diag/etapa3/<item>/` (brief, red, green, notes, eval do avaliador).
- Nenhum push foi feito; tudo em `main` local.
