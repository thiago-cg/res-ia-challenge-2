# E2.0 — replay da geração sobre os pools de 09/11 (coorte de 40)

Autor: green-replay (implementador). Data: 2026-11-26 (America/Sao_Paulo).
Item: **E2.0** — medir `citation_coverage` e `citation_groundedness` com o prompt v3 sobre uma
recuperação fixa e registrada.
Rodada: `e20-real-40`, executada com `scripts/benchmark_replay.py` no commit `b9b5b8b`.
Artefatos (gitignored, `.gitignore:49`): `data/eval/runs/e20-real-40.{jsonl,json,meta.json}`.
Todos os números abaixo saem do `meta.json` e do sidecar; o comando de cada um está no §8.

```
sha256  e20-real-40.jsonl     f02224d7c819e9989418824d4c5898053c59938dd8c9aaab5f19aa1df63171f3
sha256  e20-real-40.json      5c63f2801755792f068ea569b00218024f83521eb6137bc53b72b50e0b634d58
sha256  e20-real-40.meta.json e9d3a6c04e92bce0a380fefa02b6f2e23abeed3c816f932aeb956206db91ba53
```

> **Proveniência.** A rodada é anterior às correções B1–B6 da avaliação independente
> (`.diag/etapa2/e2.0/eval.md`, corrigidas em `.diag/etapa2/e2.0/green.txt` §13). Nenhuma delas muda
> estes números neste corpus: B1 afeta só a data de hidratação (a única pergunta tocada é a q080, com
> data extraída 2025-01-01, e o corpus local tem **uma** versão por dispositivo — 350/350 na versão 1,
> então o texto hidratado é o mesmo); B2–B5 não alteram uma rodada já concluída; B6 só muda o
> `as_of` registrado e o `--report-only`. Por isso o `meta.json` não tem `on_date_origem` nem
> `as_of_origem` — esses campos nasceram depois.

---

## 1. Escopo: o que estes números são

| dimensão | condição desta rodada |
| --- | --- |
| **recuperação** | replay de `data/eval/_pools_150.json`: por pergunta, as 4 listas que o índice de **09/11** devolveu (dense no Qdrant, lexical no FTS do Postgres) × variante `raw`/`expanded`; aqui variante **expanded**, RRF `k=60`, peso lexical **0.2**, teto **3** por artigo, corte em **10**, ordem `item` (teto→corte) |
| **mundo de 43 (pré-1.3b)** | o pool foi gerado **antes** da regra de expansão do item 1.3b: das 110 perguntas, 43 tinham expansão na geração, e q032/q036/q038 tiveram `expanded` sem expansão efetiva. O texto da subpergunta usa a expansão **de hoje** (43→46), mas as listas são as de 09/11 |
| **modelo** | `openrouter/free` — é um **roteador**: o modelo efetivamente servido varia por chamada e **não** é registrado nos artefatos. O meta grava a rota pedida (`llm.model`), não o modelo servido. Nenhum modelo concreto é reivindicado para esta rodada: nomes de modelo que tenham aparecido em sondagens isoladas desta sessão pertencem a chamadas de diagnóstico, não a esta medição |
| **prompt** | v3 (`PROMPT_VERSION`), `max_tokens=0` (produção, sem teto), `max_attempts=2`, `--min-interval 10`, `timeout 90 s`, `provider_only=""` (sem o pin `deepinfra/fp8` do `.env`) |
| **coorte** | `--split test --limit 40`: 40 perguntas = **35 respondíveis** + 2 emergência + 3 fora-do-corpus; por categoria 17 medida_protetiva, 7 servicos, 6 acao_penal, 5 prazo |
| **o que NÃO é** | produção. Não há índice vivo, nem embed, nem busca vetorial; o corpus é o local (9 376 linhas após dedupe, uma versão por dispositivo) e o snapshot é de 09/11 |
| **teto** | `recall@10` do replay = **0.7904761904761906** = teto **renderizado** da coorte (F9). Teto do pool em k=50: dense 0.90 / fts 0.5142857142857142. q032/q036/q038 não têm ouro em **nenhuma** das 4 listas |

Contexto do prompt: 10 dispositivos renderizados por pergunta (média 10.0), **0 truncados**, tokens p50
2 374 / p95 3 015 (limite 6 000). Hidratação: 350/350 pares resolvidos pela data do fato (0 por janela,
0 faltando, `suspeita=false`).

---

## 2. O que foi medido

### 2.1 Recuperação (replay) — o teto do que a geração podia citar

| métrica | valor |
| --- | --- |
| recall@10 | **0.7904761904761906** |
| article_recall@10 | 0.8761904761904762 |
| recall_per_question (completo@10) | 0.6571428571428571 |
| mrr@10 | 0.5135487528344671 |
| nDCG@10 | 0.5475662867161519 |

### 2.2 Geração — a medição do item

| bloco | métrica | valor | n |
| --- | --- | --- | --- |
| **cobertura** | `citation_coverage` / `gold_citation_share` (respondíveis) | **0.6619047619047619** | 35 |
| | desfecho **aceita** | **0.6888888888888889** | 30 |
| | desfecho **fallback_llm** | 0.625 | 4 |
| | desfecho **absteve_modelo** | 0.0 | 1 |
| **lastro** | `citation_groundedness` (citado ⊆ contexto) | **1.0** | 35 |
| | `groundedness` (claims com suporte) | 0.8571428571428571 | 35 |
| **aderência** | `citation_precision` | 0.2704081632653061 | 35 |
| **abstenção** | abstenção entre respondíveis | 0.14285714285714285 | 5/35 |
| | `abstention_accuracy` do harness (no agregado `.json`) | 0.868421052631579 | 33/38 |
| | `emergency_routing` | 1.0 | 2/2 |
| **P13** | eventos / perguntas / por tipo | **0 / 0 / {}** | 36 chamadas de geração |
| **chamadas** | `geracao.chamadas` (geração) | **36** = 35 perguntas + a 2ª tentativa de q038 | 36 |
| | `rede.chamadas_http` / `rede.chamadas_logicas` | **37 / 37** = 36 de geração **+ 1 preflight** | — |
| | segunda chamada | q038 (2 tentativas; `error_kind` final `outro` — o da 1ª tentativa não é registrado) | 1 |
| **desfechos** | aceita 30 · fallback_llm 4 · absteve_modelo 1 · guardrail 2 · não medido 3 | — | 40 |
| **latência** | p50 / p95 (`PipelineResult`, 40 linhas) | 29 604.744100011885 / 123 264.7685999982 ms | 40 |
| | generate / search / fuse / verify (média) | 51 661.28703428466 / 1.4023942881197269 / 0.1456428601938699 / 0.7523914275225252 ms | 35 |
| **integridade** | registros · recarga · cobertura recalculada · bate com agregado | 40 · 40 · **0.6619047619047619** · **true** | 40 |

Desfechos por pergunta: aceita = 30 qids; **fallback_llm = q002, q038, q042, q058**; absteve_modelo =
**q032**; guardrail = q012, q014; não medido (sem pool) = q016, q018, q020.

O agregado do harness **reprova** nos limiares (`passed=false`, 8 falhas: recall 0.7905 < 0.85,
cobertura 0.6619 < 0.80, groundedness 0.8571 < 0.95, `citation_precision` 0.2704 < 0.95, p95
123 264.8 > 8 000 ms, entre outras). Isso é esperado e não é o objeto do item: a recuperação é replay, a
coorte é fixa e a p95 não é comparável à de produção. O item **mede**; o limiar é do E2.1/G3.

---

## 3. A leitura obrigatória (R1 do plano)

**A cobertura comparável ao prompt é a do desfecho `aceita`: 0.6888888888888889 (n=30).** O agregado
de 0.6619047619047619 mistura três coisas diferentes:

1. **30 respostas aceitas do modelo** — 0.6889;
2. **4 linhas que não são resposta do modelo** — caíram em `build_safe_answer`, que **cita os
   dispositivos recuperados** (0.625 nessas 4 linhas);
3. **1 abstenção do modelo** (q032), que por definição cita 0.

Se as 4 linhas de fallback contassem como o que são — falha de geração, **zero** de aderência ao gabarito
do modelo — o agregado seria **0.5904761904761905**. A diferença de **7,14 pontos percentuais** entre
0.6619 e 0.5905 é **lastro do fallback**, não aderência do prompt. Ler o agregado sem essa separação
superestima o modelo em ~7 pp nesta coorte.

Segundo número de leitura: das 30 aceitas, o modelo citou **83,8%** do que o contexto lhe oferecia
(0.6888888888888889 / 0.8222222222222223, o teto *daquelas mesmas 30*). Em 14 das 30 a cobertura foi
**1.0** (citou todo o ouro disponível); em 2 foi **0.0** (citou contexto, mas nenhum dispositivo de ouro).
Média de **4,83 citações** por resposta aceita (145 citações no total) contra 10 dispositivos no contexto —
o modelo não citou o contexto inteiro, o que é o comportamento que a regra de duas mãos do prompt v3 pede.

---

## 4. Comparação com `arms_denso.json`

O braço é `rag_denso` (n=40) em `data/eval/arms_denso.json` — o arquivo é um contêiner
`{"arms": {"rag_denso": {...}}}`, não um relatório plano. Comparação **agregada, não pareada**: o
arquivo não tem métrica por pergunta (N7 do plano). **Este bloco não está no `meta.json` desta rodada**
(ela não foi executada com `--compare-arms`): a tabela abaixo foi calculada do arquivo do braço, e o
delta depende do recorte (§5b).

| métrica | replay `e20-real-40` | braço `rag_denso` | leitura |
| --- | --- | --- | --- |
| recall@10 | 0.7904761904761906 | 0.780952380952381 | a recuperação replay é fiel: +0.0095 |
| `citation_coverage` | 0.6619047619047619 | **0.6809523809523809** | agregado **pior** que o braço |
| cobertura (aceita, n=30) | 0.6888888888888889 | — (o braço não separa desfecho) | +0.0079 vs 0.681 |
| `groundedness` | 0.8571428571428571 | 0.8857142857142857 | -0.0286 |
| `citation_precision` | 0.2704081632653061 | 0.3062471655328798 | -0.0358 |
| `abstention_accuracy` | 0.868421052631579 | 0.8947368421052632 | -0.0263 |
| latência p50 | 29 604.744100011885 ms | 106 619.22440000126 ms | não comparável (modelo e `max_tokens` diferentes) |

**As quatro ressalvas obrigatórias (plano §2.1), todas válidas para esta tabela:**

1. **Recuperação replay ≠ produção.** A lista vem do snapshot de **09/11** (`_pools_150.json`, não
   versionado) e o mundo é o **de 43** (pré-1.3b): a expansão de hoje é posterior. O ouro de **q032, q036
   e q038 não está em nenhuma das 4 listas**, então o teto medível da coorte é **0.90** e o teto
   *renderizado* é **0.7905**. Nenhum ganho pode ser atribuído a essas 3 perguntas.
2. **Modelo diferente e não registrado no braço.** `arms_denso.json` não guarda o modelo; esta rodada usa
   `openrouter/free`, um roteador cujo modelo servido varia por chamada. A diferença de cobertura **não
   isola o prompt**: mistura modelo, prompt e recuperação.
3. **A métrica do harness não é só do modelo.** Quando a geração falha e cai em `build_safe_answer`, as
   citações do fallback são os dispositivos recuperados e entram em `citation_coverage` (§3). Nesta
   rodada são 4 linhas e 7,14 pp.
4. **Citação de ancestral.** `_render_answer`/`_ancestor_citations` acrescenta o artigo-pai quando o
   modelo cita uma folha e o artigo está no contexto. A cobertura é sobre o conjunto **pós-acréscimo** —
   constante entre braço e replay (mesmo código), mas não é "o que o modelo escolheu".

---

## 5. Achado principal

**a) O lastro se manteve: `citation_groundedness = 1.0`.** Nas **30 respostas aceitas**, **145 citações**,
todas dentro do contexto recuperado (30/30 perguntas com 1.0). Nenhuma citação inventada, nenhuma citação
de dispositivo fora do contexto, com o prompt v3 e um modelo real. É a primeira medição desse invariante
com LLM real nesta etapa; ele era garantido por construção (allowed_ids + `_render_answer` + `verify`) e
agora está **medido**.

**b) O sinal da comparação depende do denominador — e o efeito do prompt não foi medido.** Contra o
agregado do braço (**0.6809523809523809**): nas 30 aceitas, 0.6888888888888889 (**+0,79 pp**); no
agregado comparável de 35 respondíveis, 0.6619047619047619 (**−1,90 pp**); incluindo a abstenção da q032
como zero (n=31), 0.6666666666666667 (**−1,43 pp**). O braço não separa desfecho, então nenhum recorte é
like-for-like, e o +0,79 pp escolhe a fatia mais favorável. **O efeito do prompt v3 não é identificado
por esta comparação** (§7/N10).

**c) Declarado não atribuído e não medido.** (i) n = 30 aceitas (35 respondíveis): o desvio descritivo
das 30 é 0.3238 (SE ≈ 0.0591, ~5,9 pp), mas **não há teste pareado** — o braço não tem métrica por
pergunta; (ii) o braço **não registra o modelo**, e esta rodada usa um roteador cujo modelo servido varia;
(iii) a recuperação difere (snapshot de 09/11, mundo de 43). O que se pode afirmar é só o que foi medido:
sob o prompt v3, **lastro 1.0** e cobertura observada de 0.6889 (aceitas) / 0.6619 (35), com teto
renderizado 0.7905 — e **não** que o prompt v3 tenha movido ou deixado de mover a aderência.

**d) Onde a cobertura cai (sidecar).** Por categoria, nas respondíveis: ação penal 0.500 (recall 0.500 —
o modelo atingiu o teto), medida protetiva 0.794 (recall 0.853), prazo 0.533 (recall 0.933), serviços 0.571
(recall 0.786). As maiores folgas estão em **prazo** e **serviços**: o contexto oferecia o dispositivo e a
resposta não o citou — é onde uma próxima iteração do prompt teria o que ganhar, não onde a recuperação
falhou.

**e) As 3 perguntas estruturalmente inalcançáveis.** q032 (absteve), q036 (aceita com cobertura 0) e q038
(fallback com cobertura 0) têm ouro `stj-sum-542` **ausente de todos os pools**. A abstenção da q032 é
**consistente** com esse ouro ausente — mas o texto entregue é o genérico do `fallback_abstain` ("Não
encontrei base suficiente..."), que **não** nomeia dispositivo nem regime; a justificativa específica do
modelo só sobrevive em `trace.generation.abstain_reason`. Nesses três casos o desempenho é limitado pela
**recuperação registrada**, e nenhum ganho pode ser creditado a eles.

---

## 6. P13 = 0 e os 4 fallbacks

**P13 = 0 é um achado de formato — e não de validade.** Em **`geracao.chamadas = 36`** chamadas de
geração (35 perguntas + a 2ª tentativa de q038) houve **0 rejeições de schema**: `schema_errors=0`,
`rejections=[]`, `p13.por_tipo={}`. Isso diz que nenhuma saída foi recusada por JSON malformado, schema
inválido ou `device_id` fora do contexto — **não** que todas devolveram saída válida: foram **31 saídas
válidas** (30 aceitas + a abstenção válida da q032) e **4 perguntas sem saída** (q002, q038, q042, q058,
todas `fallback_llm`). O medo de P13 alto com modelo gratuito **não se confirmou** nesta rodada.

**Os 4 fallbacks são limitação operacional do roteador, não erro de schema.** As 4 linhas
(q002, q038, q042, q058) terminam com `error_kind` final **`outro`**: **HTTP 200 sem conteúdo** — o
provedor respondeu OK e devolveu `message.content` vazio, o que o cliente do projeto reporta como
`LLMUnavailable("LLM returned an unexpected response")`. Nenhuma delas tem `error_kind="schema"`:
`schema_errors=0`, `rejections=[]` em todas.

**q038 é o único caso de duas tentativas** (`attempts=2`, `calls=2`), e o sidecar guarda **um**
`error_kind` — o da última tentativa (`outro`). A primeira **não** foi de transporte: se tivesse sido,
o laço retornaria na hora (`attempts=1`) e `rede.erros_transporte.outro` seria 5, não 4. Como
`schema_errors=0` e `rejections=[]`, ela passou pela chamada e não produziu saída aceita — o
caminho só pode ter sido `InvalidCitation` em `_render_answer` ou `verify` pedindo regeneração;
**qual dos dois não está registrado**. 4/36 chamadas = **11,1%** de perda por rota.

O mecanismo já está caracterizado (probe de 1 POST, documentado em
`.diag/etapa2/e2.0/green.txt` §5): as rotas gratuitas incluem **modelos de raciocínio**; quando o
orçamento de tokens acaba no *reasoning*, o `content` volta `null` e `finish_reason="length"`. Com
`--max-tokens 0` (o desta rodada, igual à produção) o fenômeno **persiste em 4/36**. Com 900, os
dois diagnósticos desta sessão (sondagem do prompt real e o smoke da q002) devolveram conteúdo vazio —
**indicativo**, não medido nas 40, de que um teto baixo é incompatível com rotas de raciocínio.
Consequência para a leitura: o agregado dessas 4 linhas mede o `build_safe_answer`, não o
modelo — daí a separação do §3.

---

## 7. Não medido (e por quê)

| # | não medido | por quê | onde está registrado |
| --- | --- | --- | --- |
| N1 | recall/cobertura **de produção** | Postgres/Qdrant inacessíveis; pools de 09/11 | `meta.recuperacao.fonte`, `gold_ausente_em_todos_os_pools`, `teto_pool_at_50` |
| N2 | efeito da expansão **1.3b** (43→46) sobre recuperação/cobertura | o ouro de q032/q036/q038 não está em nenhuma lista | idem + §5(e) |
| N3 | cobertura "pura do modelo" sem fallback e sem ancestral | o harness mistura (`build_safe_answer`, `_ancestor_citations`) | §3; formalizar é E2.3/G3 |
| N4 | juiz semântico (P6/P3) e faithfulness NLI | não há juiz implementado | `meta.nao_medido` |
| N5 | latência da recuperação **real** (embed/search/Qdrant) | o replay não tem busca vetorial; `search` aqui é hidratação + expansão de artigo | `trace.latency_ms.embed=null`, `expand=null` |
| N6 | custo em US$ | `openrouter/free` não devolve preço por token no caminho | `meta.rede` conta chamadas, não dinheiro |
| N7 | comparação **pareada** (bootstrap/McNemar) e o bloco `comparacao` | `arms_denso.json` não tem métrica por pergunta; a rodada **não** foi executada com `--compare-arms`, então o `meta.json` **não tem** bloco `comparacao` | `meta.nao_medido[campo="comparacao.pareado"]`; a tabela do §4 foi calculada do arquivo do braço, não do meta |
| N8 | comportamento com `max_tokens` diferente | esta rodada usou 0; 900 é outra condição | `meta.llm.max_tokens` |
| N9 | abstenção de fora-do-corpus comparável ao braço | sem pool para q016/q018/q020 | `trace.controle="abstencao_nao_medida_pool_ausente"` |
| N10 | **efeito causal do prompt v3** (movimento de aderência ao gabarito) | exigiria braço com o mesmo modelo **e** a mesma recuperação, ou ablação do prompt; o braço `rag_denso` não registra o modelo, veio de outro snapshot e não tem métrica por pergunta | `meta.nao_medido`, §5(b)(c) |

---

## 8. Comando de cada número

Todos da raiz, com `.venv\Scripts\python.exe`. Os artefatos são de `data/eval/runs/`.

| número | comando |
| --- | --- |
| coorte e desfechos | `python -c "import json;m=json.load(open('data/eval/runs/e20-real-40.meta.json',encoding='utf-8'));print(m['coorte']['respondiveis'],m['geracao']['desfechos'])"` |
| recall@10 / teto | `python -c "import json;m=json.load(open('data/eval/runs/e20-real-40.meta.json',encoding='utf-8'));print(m['recuperacao']['recall_at_10'],m['recuperacao']['teto_pool_at_50'])"` |
| cobertura agregada | `python -c "import json;m=json.load(open('data/eval/runs/e20-real-40.meta.json',encoding='utf-8'));print(m['medido']['citation_coverage'])"` |
| cobertura por desfecho | `python -c "import json;m=json.load(open('data/eval/runs/e20-real-40.meta.json',encoding='utf-8'));print(m['medido']['citation_coverage_por_desfecho'])"` |
| groundedness / citation_groundedness / precision | `python -c "import json;m=json.load(open('data/eval/runs/e20-real-40.meta.json',encoding='utf-8'));print(m['medido']['groundedness'],m['medido']['citation_groundedness'],m['medido']['citation_precision'])"` |
| abstenção | `python -c "import json;m=json.load(open('data/eval/runs/e20-real-40.meta.json',encoding='utf-8'));r=json.load(open('data/eval/runs/e20-real-40.json',encoding='utf-8'));print(m['medido']['abstencao_respondiveis'],r['abstention_accuracy'])"` |
| P13 | `python -c "import json;m=json.load(open('data/eval/runs/e20-real-40.meta.json',encoding='utf-8'));print(m['geracao']['p13'],m['geracao']['erros'])"` |
| chamadas e orçamento | `python -c "import json;m=json.load(open('data/eval/runs/e20-real-40.meta.json',encoding='utf-8'));print(m['rede'])"` |
| latência | `python -c "import json;m=json.load(open('data/eval/runs/e20-real-40.meta.json',encoding='utf-8'));print(m['medido']['latency_p50_ms'],m['medido']['latency_p95_ms'],m['medido']['latency_por_etapa'])"` |
| integridade (A5) | `python -c "import json;m=json.load(open('data/eval/runs/e20-real-40.meta.json',encoding='utf-8'));print(m['integridade'])"` |
| qids de cada desfecho | `python -c "import json;from collections import defaultdict;d=defaultdict(list);[d[json.loads(l)['trace']['generation']['final']].append(json.loads(l)['qid']) for l in open('data/eval/runs/e20-real-40.jsonl',encoding='utf-8')];print(dict(d))"` |
| cobertura das aceitas e teto delas | `python -c "import json;r=[json.loads(l) for l in open('data/eval/runs/e20-real-40.jsonl',encoding='utf-8') if json.loads(l)['respondivel'] and json.loads(l)['trace']['generation']['final']=='aceita'];print(len(r),sum(x['metricas']['citation_coverage'] for x in r)/len(r),sum(x['metricas']['recall_at_10'] for x in r)/len(r))"` |
| lastro nas aceitas | `python -c "import json;r=[json.loads(l) for l in open('data/eval/runs/e20-real-40.jsonl',encoding='utf-8') if json.loads(l)['trace']['generation']['final']=='aceita'];print(sum(len(x['geracao']['citacoes']) for x in r), all(x['metricas']['citation_groundedness']==1.0 for x in r))"` |
| braço | `python -c "import json;a=json.load(open('data/eval/arms_denso.json',encoding='utf-8'))['arms']['rag_denso'];print({k:a[k] for k in ('n_questions','recall_at_10','citation_coverage','groundedness','citation_precision','abstention_accuracy')})"` |
| sha256 | `Get-FileHash data/eval/runs/e20-real-40.* -Algorithm SHA256` |

---

## 9. Reprodutibilidade e integridade

- **Contraprova interna (A5):** `integridade.coverage_recalculada = 0.6619047619047619` — a média de
  `metricas.citation_coverage` relida do sidecar **é** o agregado, `bate_com_agregado = true`.
- **Reconstruir o meta e a comparação sem refazer chamadas:** copie os três arquivos para outro
  `run_id` e rode `--report-only` (ele reusa o `as_of` do meta, nunca `today()`):
  ```
  Copy-Item data/eval/runs/e20-real-40.jsonl     data/eval/runs/ro-copia.jsonl
  Copy-Item data/eval/runs/e20-real-40.json      data/eval/runs/ro-copia.json
  Copy-Item data/eval/runs/e20-real-40.meta.json data/eval/runs/ro-copia.meta.json
  .venv\Scripts\python.exe scripts/benchmark_replay.py --report-only --run-id ro-copia --compare-arms data/eval/arms_denso.json
  ```
  **Não rode `--report-only` com o `run_id` original:** ele sobrescreveria o `meta.json` e a versão
  reconstruída perde `rede.chamadas_http` (vira `null`), `orcamento`, `preflight` e o `trace` de
  transporte — exatamente a evidência de A4/A6.
- **Código de saída no terminal:** rodar o script com `2>&1` no PowerShell faz o `$LASTEXITCODE` virar
  **1** mesmo quando o processo termina em 0 (o PowerShell converte o stderr em erro de comando nativo).
  Não é falha do script: os três artefatos foram gravados e o exit real é 0. Para conferir, rode sem
  `2>&1` ou leia `$LASTEXITCODE` de um processo cujo stderr não seja mesclado.
- **Versão do script:** `b9b5b8b` (antes das correções B1–B6). Elas não mudam estes números (§proveniência),
  mas uma re-execução futura gravará `on_date_origem`, `as_of_origem` e `integridade.metricas_legado` no
  meta.

---

## 10. O que este relatório autoriza concluir

1. Com o prompt v3, **o lastro é integral**: 145 citações, zero fora do contexto, em 30 respostas aceitas
   (`citation_groundedness = 1.0`).
2. **O efeito do prompt v3 na aderência ao gabarito não foi medido** (N10): sob o prompt, 0.6889
   (aceitas, n=30) e 0.6619 (35); contra o agregado do braço (0.68095) o sinal depende do denominador
   (+0,79 pp nas aceitas; −1,90 pp no agregado comparável; −1,43 pp com a q032 como zero), sem teste
   pareado e com modelo e recuperação não controlados. Não se afirma efeito **nem** ausência de efeito.
3. O **formato** foi confiável: P13 = 0 (nenhuma rejeição de schema) em 36 chamadas de geração — 31
   saídas válidas e 4 sem conteúdo; a perda operacional foi do roteador free (4 chamadas com HTTP 200 sem
   conteúdo), não do schema.
4. O agregado de cobertura **não** deve ser lido como desempenho do modelo: 7,14 pp dele vêm do fallback
   que cita os recuperados.
