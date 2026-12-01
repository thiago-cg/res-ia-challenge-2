# Etapa 4 — o sistema vivo (stack real, G5 e G6)

Data: 2026-11-29. Commits da etapa: `3294445` (E4.3) e os do fechamento.

## 1. Sumário

A Etapa 3 terminou com Docker inacessível. Nesta etapa o stack subiu: Postgres com **10.797
versões de dispositivo já vetorizadas** (qwen3-embedding-8b, 1024 dimensões) e Qdrant vazio. Com
isso foi possível medir o sistema **como ele roda**, não sobre snapshot:

| pergunta | resposta medida |
| --- | --- |
| Qual o recall@10 ao vivo, nas 150? | **0,6197** (110 respondíveis) |
| Quanto do ouro está no pool a 50? | **0,90** (dense e fused); 24 de 209 dispositivos (11,5%) ficam de fora |
| A perda é seleção ou indexação? | **seleção/profundidade**: os 24 ausentes existem e estão vigentes; em top-500 do denso aparecem entre as posições 2 e 240 |
| Aumentar a profundidade resolve? | **+5,45 pp** de recall@10 indo de 50 para 200 (IC95 [+0,91; +10,91] pp) |
| O teto por artigo atrapalha? | não: 3 vs 8 é indiferente (diferença dentro do ruído) |
| A expansão determinística serve para algo? | **sim, muito**: sem ela o recall cai de 0,6197 para 0,4561 (−16,4 pp) |
| Qual a latência da recuperação? | p50 **1,45 s**, p95 3,17 s |
| Uma regra de vocabulário nova (FONAR) ajuda? | **testada e rejeitada**: ganha no FTS, empata no RRF e piora no split de teste |
| Qual a latência ponta a ponta? | p50 **82,6 s**, p95 **260,8 s** (orçamento: 8 s) |
| O juiz (G6) funciona com a cota gratuita? | **sim, com modelo fixado**: ernie calibrOU 11/11; correção 0,763 e relevância 0,829 (n=20) |

## 2. O que o stack revelou (e o `.env` dizia errado)

- Containers `dsh-45972179-e211-db-1` (pgvector/pg17) e `...-qdrant-1` de pé; 5432/6333/6334
  abertos. Postgres `violencia`: 10.548 devices, 10.797 `device_versions`, **todas** com
  `embedding` (1024 dims), `embedding_model=qwen/qwen3-embedding-8b`, `indexed_at` preenchido.
  Qdrant: **nenhuma coleção**.
- `.env` estava inconsistente com esse banco em dois pontos, ambos corrigidos em execução e
  registrados como pendência de configuração:
  1. `DENSE_BACKEND=qdrant` com Qdrant vazio — a busca densa devolveria nada. A rodada usou
     `pgvector`, onde os vetores estão.
  2. `OPENROUTER_EMBEDDING_DIMENSIONS=4096` contra uma coluna `vector(1024)` — a consulta
     falharia por dimensão. A rodada usou `1024`.
- `OPENROUTER_PROVIDER_ONLY=deepinfra/fp8` fixa o chat num provedor que não serve
  `openrouter/free`: dá `404 No allowed providers are available for the selected model`. E
  variável de ambiente **vazia não sobrescreve** o `.env` (pydantic-settings trata como ausente);
  o override teve de ser em processo (`Settings.model_copy`).
- Política do provedor, medida:
  - `provider.data_collection=deny` **filtra provedores gratuitos que treinam com os dados**
    (`liquid/lfm`, `nvidia/nemotron` → 404 "Free model training");
  - `zdr=true` → 404 (nenhum endpoint free com retenção zero); `zdr=false` → 200;
  - `openrouter/free` roteia para modelos de **raciocínio** e devolve `content=null` com
    `finish=length`; `google/gemma-4-26b-a4b-it:free` funciona quando o pool compartilhado não
    está em 429.

## 3. Recuperação ao vivo nas 150 (`pgvector` + FTS, sem LLM)

| métrica | valor |
| --- | ---: |
| recall@10 | **0,6197** |
| article_recall@10 | 0,7197 |
| recall_per_question | 0,4636 |
| MRR@10 | 0,4225 |
| nDCG@10 | 0,4251 |
| pool@50 dense | **0,90** |
| pool@50 fts | 0,5167 |
| pool@50 fused | **0,90** |
| latência p50 / p95 | 1,45 s / 3,17 s |

Por categoria (recall@10): `prazo` **0,9722** (n=12), `acao_penal` 0,6875 (n=32),
`medida_protetiva` 0,6023 (n=44), `servicos` **0,3636** (n=22).

**O ouro que não aparece.** 24 dispositivos-ouro (11,5% de 209) não estão em nenhum pool. Todos
**existem** no banco e estão **vigentes na data do fato** — não é dado faltando nem rótulo errado.
Sonda em top-500: 20 dos 24 aparecem no denso entre as posições **2 e 240** (q117 em 2, q106 em 12,
q103 em 28, q063 em 37); só q073 não aparece nem em 500. O FTS acha 4 deles. Conclusão: a perda é
**profundidade/seleção**, não indexação — coerente com o P1 (pool 0,90 ≥ teto 0,90, recall 0,62).

A categoria `servicos` é o caso agudo: 11 perguntas compartilham o mesmo par de ouro
(`cnj-rc-5-2020/art1` e `/art4`, o FONAR) e **nenhuma** recupera os dois; a busca devolve os
artigos vizinhos (`art2`, `art3`, `art5`) da mesma resolução. É vocabulário: a pergunta diz
"formulário de avaliação de risco" ou "FONAR", e o dispositivo que institui o formulário não é o
que mais se parece com a pergunta no embedding.

## 4. Sweep ao vivo: profundidade do pool × teto por artigo

Cohort: 55 respondíveis do split `test`. Cada braço = uma rodada completa de recuperação
(150 perguntas); comparação pareada por pergunta, bootstrap de perguntas B=10.000, semente 20261129.

| braço | recall@10 | article@10 | completo@10 | MRR | nDCG | p50 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| d50 c3 (produção) | 0,6273 | 0,7455 | 0,4727 | 0,4247 | 0,4310 | 1,63 s |
| **d200 c3** | **0,6818** | **0,7818** | 0,5455 | 0,4053 | 0,4356 | 1,71 s |
| d200 c8 | 0,6727 | 0,7636 | **0,5636** | 0,3901 | 0,4269 | 1,56 s |
| d50 c8 | 0,6424 | 0,7515 | 0,4909 | 0,4250 | 0,4362 | 1,57 s |

| comparação | delta recall@10 | IC95 | ganhou/perdeu |
| --- | ---: | --- | --- |
| d200 c3 vs produção | **+5,45 pp** | [+0,91; +10,91] pp | 5 / 0 |
| d200 c8 vs produção | +4,55 pp | [+0,91; +8,18] pp | 5 / 0 |
| d50 c8 vs produção | +1,52 pp | [0,00; +3,94] pp | 2 / 0 |

Ler: **profundidade importa** (o offline sweep da Etapa 2 não podia ver isso — os pools congelados
já vinham truncados em 50) e **o teto por artigo não é o gargalo**. McNemar exato fica em
p = 0,0625 (5 discordantes), então a afirmação é "IC da média exclui zero; o teste de sinais é
limítrofe com n=55" — não "p < 0,05".

> **Errata da Etapa 5 (E5.1b).** Este sweep passa `max_candidates=depth` em cada braço; a
> produção mantém 150. Rodando o pipeline de produção (depth 200 × 150 candidatos) nas 110
> respondíveis das 150 perguntas, o ganho é **+2,58 pp** (0,6470 vs 0,6212; IC95 [+0,76; +4,85];
> McNemar p = 0,03125), e não os +5,45 pp acima: parte do efeito medido aqui era o teto do pool,
> não a profundidade. O default 200 adotado se sustenta pelo número de produção; ver
> [etapa5-producao.md](etapa5-producao.md).

## 5. A expansão determinística é load-bearing

Mesma coorte de 110 respondíveis, com `QUERY_EXPANSION` ligada e desligada, pareado:

| | recall@10 | article@10 | completo@10 | pool@50 dense |
| --- | ---: | ---: | ---: | ---: |
| com expansão (produção) | **0,6197** | 0,7197 | 0,4636 | 0,90 |
| sem expansão | 0,4561 | 0,5879 | 0,3091 | 0,7576 |

Delta **−16,36 pp** ao desligar (IC95 [−23,33; −9,85] pp; 26 perguntas pioram, 3 melhoram;
McNemar p = 1,5 × 10⁻⁵). Qualquer discussão sobre "tirar a expansão para simplificar" está
encerrada: ela é o que sustenta o recall.

## 6. Uma regra nova testada e rejeitada (FONAR)

Hipótese: acrescentar o nome canônico do formulário quando a pergunta fala em FONAR/"formulário de
avaliação de risco". No FTS puro, a expansão `Formulário Nacional de Avaliação de Risco instituir`
melhora 5 das 11 perguntas da família e não piora nenhuma. **No pipeline, não se sustenta**:

| | delta recall@10 | IC95 | ganhou/perdeu |
| --- | ---: | --- | --- |
| todas as 110 | +0,61 pp | [−1,67; +2,88] pp | 4 / 3 |
| dev (55) | +1,82 pp | — | 2 / 0 |
| test (55) | **−0,61 pp** | — | 2 / 3 |

Rejeitada. O motivo provável é estrutural: com peso lexical 0,2 no RRF, um ganho no FTS é diluído
pelo denso, e o vocabulário acrescentado desloca o embedding da consulta. Fica registrado como
tentativa medida, não como melhoria.

## 7. G5 — latência ponta a ponta (stack vivo, LLM remoto)

Rodada completa: 40 perguntas do split `test` (35 respondíveis), `RETRIEVAL_PATH=fallback`,
`DENSE_BACKEND=pgvector`, `openrouter/free`, `min_interval=15 s`, `max_tokens` ilimitado do
settings (0). Duração total: **3.767 s** (~94 s por pergunta).

| métrica | valor | limiar | veredito |
| --- | ---: | ---: | --- |
| latência p50 | **82,6 s** | — | — |
| latência p95 | **260,8 s** | 8,0 s | **reprova por 32×** |
| recall@10 | 0,7095 | 0,85 | reprova |
| `gold_citation_share` | 0,6476 | 0,80 | reprova |
| `groundedness` | **1,0000** | 0,95 | passa |
| `citation_groundedness` | **1,0000** | 1,00 | passa |
| `citation_precision` (diagnóstico) | 0,2922 | — | — |
| `abstention_accuracy` | 0,9737 | 0,80 | passa |
| `emergency_routing` | 1,0000 | 1,00 | passa |

Leitura: **a latência é o bloqueio operacional**, e ela não é da recuperação. A recuperação ao vivo
custa p50 **1,45 s** (p95 3,17 s, §3); o resto é geração. Com um modelo gratuito auto-roteado, p50 de
82,6 s é o provedor, não o pipeline — mas é o que existe hoje para medir G5, e o veredito do gate é
o medido, não o desejado.

Nesta rodada não houve fallback (2 abstenções entre as 40, 0 respondível com `claims=0`), e as 19
perguntas que reprovam o critério por pergunta falham por recall/cobertura de citação, não por
quebra de formato.

**Atribuição.** Dos 43 dispositivos-ouro que entraram no top-10, **38 foram citados**
(cobertura condicional **0,8837**): a geração perde ~12% do ouro que já estava no contexto — P5,
falha de atribuição, não de recuperação. É o que separa recall 0,7095 de cobertura 0,6476.

Por categoria (35 respondíveis): `acao_penal` n=6 recall 0,833/cobertura 0,833;
`medida_protetiva` n=17 0,765/0,765; `prazo` n=5 0,867/0,733; `servicos` n=7 **0,357/0,143** — a
mesma família FONAR de §3, agora com a geração junto: o modelo cita menos do que recupera.

**Ressalvas de medição.** (a) `openrouter/free` troca de modelo por chamada; a latência não é de um
modelo específico. (b) `trace.latency_ms` chegou nulo nesta rodada porque o processo começou antes
do E4.3 (instrumentação commitada em `3294445`); a decomposição medida é a de §3 (recuperação) e a
diferença para o total. (c) O meta desta rodada é do protótipo `.diag/etapa4/run_live.py` (sem
`git_commit`); o runner versionado `scripts/run_live_eval.py` reproduz o mesmo caminho e foi
exercitado em `--dry-run` e em 3 perguntas reais na aceitação do E4.2.

## 8. G6 — juiz de correção, relevância e lastro

O instrumento é o da Etapa 2 (`scripts/judge_run.py`: duas rubricas isoladas, grade fechada,
Wilson, kappa quadrática, `--resume`). Levaram-se **três tentativas** para calibrá-lo com a cota
gratuita:

| tentativa | modelo | resultado |
| --- | --- | --- |
| 1 | `openrouter/free` | calibração **reprovada** em 2 de 11 âncoras: `cal-01 answer_correctness` 0,75 vs 1,00 e `semantic_similarity` 0,75 vs 1,00 (tolerância 0). Modelos servidos: `baidu/ernie-5.5-flash-preview` e `recursive/flint-v1.0` — o roteador não é instrumento estável. `--require-calibration` recusou escrever o julgado. |
| 2 | `google/gemma-4-26b-a4b-it:free` | **10/10** chamadas `llm_indisponivel` (429 do pool compartilhado, 30–45 s cada). |
| 3 | `baidu/ernie-5.5-flash-preview:free` | calibração **11/11 ok** (5 chamadas), 20 perguntas julgadas, 75 chamadas lógicas, modelo servido 92 vezes. |

Números (n = 20 perguntas respondíveis, `--as-of 2026-11-29`):

| campo | n | média | p(1,00) | p(≥0,75) | κ da repetição |
| --- | ---: | ---: | ---: | ---: | ---: |
| `answer_correctness` | 19 | **0,763** | 6/19 | 15/19 = 0,789 | 0,877 |
| `answer_relevance` | 19 | **0,829** | 11/19 | 15/19 = 0,789 | 0,900 |
| `faithfulness_nli` | 20 | **0,863** | 10/20 | 19/20 = 0,950 | **0,583** |
| `semantic_similarity` | 19 | 0,697 | 1/19 | 15/19 = 0,789 | 0,690 |

Leitura:

- **Correção 0,763 e relevância 0,829**, com teto aritmético 20/20 (nenhuma resposta vazia): 15 de
  19 respostas têm nota ≥ 0,75 e 6 são perfeitas. Os dois campos são **estáveis** na repetição
  (κ 0,877 e 0,900), então a média é utilizável.
- **Lastro 0,863, mas κ 0,583**: o piso de ruído é alto e **nenhuma comparação entre grupos por
  lastro é conclusiva** neste n. O número serve de ordem de grandeza, não de veredito.
- **P7 medido.** Verificador determinístico (`groundedness = 1,0`) × juiz (`faithfulness = 1,0`):
  **10 casos em que ambos aprovam, 10 em que só o verificador aprova, 0 em que só o juiz aprova,
  0 em que nenhum aprova**. O verificador nunca rejeita o que o juiz aceita — ele é **necessário e
  não suficiente**: em metade da amostra há infidelidade semântica que a checagem lexical não vê.
- P6/P3 ficam **inconclusivos**: as quatro células correção × cobertura têm n < 10.
- A calibração de extremos com tolerância zero passou (cal-01 e cal-02), o que separa leniência
  de ruído.

**Ressalvas.** n = 20 de 40 (amostra declarada), um único modelo gratuito (ernie), e o juiz não é
o gerador (`mesmo modelo do gerador = False`). O sidecar original ficou intacto (sha256 antes =
depois). O relatório completo, com histogramas, grupos suprimidos e matrizes, está em
[etapa4-g6-juiz.md](etapa4-g6-juiz.md).

## 9. O que esta etapa NÃO mediu

- **Efeito causal do prompt v3**: exige braço alternativo com o mesmo modelo; não foi rodado.
- **Custo em USD**: `openrouter/free` não devolve preço no caminho.
- **Qdrant**: o índice está vazio; não foi populado nem comparado com pgvector.
- **Regeneração de pools com a expansão atual**: a rodada ao vivo substitui a necessidade dela
  para recall, mas não republica `_pools_150.json`.
- **Pool@50 como "teto do índice"**: o pool é a lista concatenada por subpergunta e truncada; com
  expansão de múltiplas variantes a evidência efetiva cobre a primeira (limite já declarado no E3.3).
- **G6 nas 40**: julgadas 20; as outras 20 exigiriam mais ~75 chamadas e cerca de 40 min.
- **Latência por etapa na rodada de 40**: o processo começou antes do E4.3; a decomposição existe
  para a recuperação (§3) e a diferença para o total é atribuída à geração.
- **Estabilidade do modelo gratuito**: o roteador serve modelos diferentes por chamada; a rodada
  de 40 não registra o modelo servido por pergunta (o runner versionado passou a ter esse gancho
  via `judge`, mas o gerador não o registra).

## 10. Comandos de cada número

Todos da raiz, com `.venv\Scripts\python.exe` e `DENSE_BACKEND=pgvector`,
`OPENROUTER_EMBEDDING_DIMENSIONS=1024`, `OPENROUTER_PROVIDER_ONLY` vazio em processo.

| número | comando |
| --- | --- |
| recuperação ao vivo (150) | `python .diag/etapa4/retrieval_now.py` → `data/eval/runs/e40-live-retrieval.{json,jsonl}` |
| sweep profundidade × teto | `python .diag/etapa4/sweep_live.py --arms 50:3,200:3,200:8,50:8` |
| comparação pareada do sweep | `python .diag/etapa4/sweep_paired.py` |
| ablação da expansão | `EXPAND=0 python .diag/etapa4/retrieval_now.py` e `python .diag/etapa4/ablation_compare.py` |
| sonda de profundidade | `python .diag/etapa4/depth_probe.py` |
| regra FONAR | `python .diag/etapa4/fonar_e2e.py` e `python .diag/etapa4/fonar_compare.py` |
| categorias | `python .diag/etapa4/gold_check.py` |
| rodada G5 (40) | `python .diag/etapa4/run_live.py --split test --limit 40 --model openrouter/free --min-interval 15 --max-falhas 6` |
| juiz (20) | `python scripts/judge_run.py --sidecar data/eval/runs/e40-live-40.jsonl --qids ... --as-of 2026-11-29 --model baidu/ernie-5.5-flash-preview:free --no-zdr --require-calibration --resume` |
| suítes | `python -m pytest tests/unit -q -p no:cacheprovider` → **1414 passed, 0 failed, 0 errors** |

## 11. Proveniência

- E4.2: `0109a53`; E4.3: `3294445`; higiene do teste de localidades: `d3b3f32`.
- Artefatos da rodada: `data/eval/runs/e40-*` (gitignored).
- Decisões de configuração (pgvector, 1024 dims, pin limpo, ZDR false) registradas em
  `.diag/etapa4/README.md` e no meta de cada rodada.
- A suíte ficou **verde pela primeira vez** (1414 passed, 0 failed, 0 errors): com o sandbox em
  acesso total o `tmp_path` voltou a funcionar, os 55 erros de ambiente sumiram e os 2 testes de
  subprocesso passaram; o único teste que então falhava expôs um bug real de portabilidade
  (fixture CSV gravado em cp1252), corrigido em `d3b3f32`.
- Nenhum push; tudo em `main` local.