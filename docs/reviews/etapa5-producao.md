# Etapa 5 — fechar o que a Etapa 4 deixou aberto

Cinco frentes, cada uma com implementação testada, medição no stack de pé e avaliação
independente: a profundidade que não chegava à produção, o Qdrant que nunca tinha dados, o
buraco de `servicos`, o juiz nas 40 e a latência com modelo fixado. Nem tudo fechou: o que não
foi medido está dito com a causa.

| item | resultado | commit |
| --- | --- | --- |
| **E5.1** profundidade 200 | default de produção, +2,58 pp medidos (IC95 [+0,76; +4,85]) | `fa9c2a6` |
| **E5.1c** `hnsw.ef_search` | o HNSW truncava o `LIMIT`; pool denso@50 0,90 → 0,9273 | `9bc48b1` |
| **E5.2** Qdrant | 10.797 vetores copiados sem reembed; paridade com pgvector | `dca9cec` |
| **E5.3** `servicos` | gargalo de **ordenação** medido (14/22 no pool, fora do top-10); rerank não medido | — |
| **E5.4** juiz nas 40 | calibração 11/11 com 1200 tokens, mas o provedor derrubou a rodada; G6 segue n=20 | — |
| **E5.5** latência fixada | p50 **42,6 s** / p95 134,7 s com modelo pinado, mas 7/20 em fallback | — |

## E5.1 — profundidade 200 em produção

Medido no pipeline real (`build_default_pipeline`, pgvector, 150 perguntas, 110 respondíveis),
setting `search_depth`, sem monkeypatch:

| braço | recall@10 | article@10 | completo@10 | n | p50 (contaminado) |
| --- | ---: | ---: | ---: | ---: | ---: |
| d50 (produção anterior) | 0,6212 | 0,7167 | 0,4818 | 110 | 2,98 s |
| **d200 (novo default)** | **0,6470** | **0,7379** | **0,5273** | 110 | 1,49 s |

Pareado: +2,58 pp (IC95 [+0,76; +4,85]; 6 ganhos, 0 perdas; McNemar p = 0,03125).
Por split: test 0,6364 → 0,6697 (+3,33 pp); dev 0,6061 → 0,6242 (+1,82 pp).
Categoria: servicos 0,3636 → 0,4545; prazo 0,9444 → 0,9722; medida_protetiva 0,6136 → 0,6250;
acao_penal igual (0,6875).
Latência: os braços rodaram sob cargas diferentes (juiz + suíte no primeiro), então a queda de
2,98 → 1,49 s **não** é efeito da profundidade. O custo isolado do passo de busca (encoder falso,
sem rede, 60 perguntas) é **149,2 ms em depth 50 e 159,7 ms em 200** (+7%): quadruplicar a
profundidade não move a agulha. A latência ponta a ponta com modelo fixado está no §5.

Por que o sweep dizia +5,45 pp: o script da Etapa 4 passa `max_candidates=depth` em cada braço;
a produção mantém 150. Quando se roda a produção (150), o ganho cai para +2,58 pp (test: +3,33).
Ou seja, o "+5,45" era profundidade × teto do pool.

Decisão: default 200; `PER_SEARCH_LIMIT=50` permanece como default histórico da função
(replays antigos) e monkeypatch da constante deixa de afetar produção.

## E5.2 — Qdrant populado e comparado

Cópia sem reembed: `--path qdrant-copy` lê `dv.embedding::text` e os metadados e sobe com
`upsert_dense_chunks`; valida a dimensão contra `embedding_dimension(conn)` antes de qualquer
upsert. Resultado: **10.797 pontos, 0 pulados, 0 erros**, float16, cosseno, alias verde.
Auditoria independente: payload idêntico ao Postgres em vigência/norm/artigo/modelo/hash
(0 divergências) e fidelidade float16 com max|Δ| ≤ 4,8e-5 e cosseno ≥ 0,99999997.

**A comparação do artefato precisa de correção de leitura.** O `hnsw.ef_search` default (40)
truncava a perna densa do pgvector: `dense_search(limit=200)` devolvia 37,6 linhas em média,
enquanto o Qdrant (full scan) devolvia 200. Com `ef_search=200`, pgvector × Qdrant dão top-200
**idênticos em 5/5**; em prefixo de mesmo tamanho, a Jaccard é 0,955 e 99,65% do pool pg está
contido no do Qdrant. O artefato mediu pgvector 0,6530 × Qdrant 0,6561 (+0,30 pp, 1 ganho/0
perdas, p = 1): o delta vem dos ~163 candidatos extras que só o Qdrant viu, não de qualidade do
índice. **Conclusão: paridade do índice denso**, e um defeito achado no caminho (E5.1c).

Custo: microbench com vetores em cache, 100 buscas de limit=200 — pgvector p50 47,6 ms / p95
1.520 ms; Qdrant p50 21,3 ms / p95 42,2 ms. A cauda é abrir conexão por busca no
`PgDenseSearcher`, não o índice; o HNSW do Qdrant ainda não estava construído
(`indexed_vectors_count=0`) e ainda assim ficou rápido com 10,8k pontos.

Decisão: `DENSE_BACKEND` continua `pgvector` (paridade não justifica troca); o Qdrant fica
populado e validado como substituto. Riscos registrados pela avaliação: pico de **+836 MB** na
validação global da cópia, `--source` ignorado e fonte vazia saindo 0 em silêncio.

## E5.1c — o HNSW do pgvector truncava a profundidade

Achado da avaliação do E5.2, confirmado por medição: com `ef_search=40`, pedir 200 linhas ao
pgvector devolvia ~38. A profundidade 200 de produção estava, na prática, limitada pelo índice.
Correção: `dense_search` passa a executar `set_config('hnsw.ef_search', ...)` com
`max(40, min(limit, 1000))` antes da consulta; testes cobrem limite pedido, piso 40 e teto 1000.
Efeito medido nas 110 respondíveis, depth 200 (`e50-depth200-efsearch.json`): **recall@10
0,6470 — igual** ao de antes da correção; o que muda é o pool: recall@50 denso **0,90 → 0,9273**
e fundido **0,90 → 0,9227**. Ou seja, a correção torna o pool verdadeiro e o `limit` honesto, mas
não compra resposta no top-10 deste corpus (a seleção já achava o ouro com o pool truncado).
Ela importa para diagnóstico e para janelas de rerank maiores que 40; fica.

## E5.3 — serviços: o gargalo é ordenação (medido); o rerank ficou não medido

Onde está o ouro, por categoria, no artefato de produção com `ef_search` corrigido:

| categoria | n | ouro todo no top-10 | no pool, fora do top-10 | ausente dos pools |
| --- | ---: | ---: | ---: | ---: |
| prazo | 12 | 11 | 1 | 0 |
| acao_penal | 32 | 20 | 12 | 0 |
| medida_protetiva | 44 | 20 | 24 | 0 |
| **servicos** | **22** | **6** | **14** | **2** |

Em `servicos`, 14 das 22 perguntas têm o ouro **no pool e fora do top-10** (posições 4–25 para
a família FONAR, 5–155 para `lmp/art8+art9`); 6 já acertam; em 2 falta um item do par no pool
amostrado. O teto de um reordenador perfeito sobre esse pool é **20/22 = 0,909**, contra 0,4545
hoje — o espaço está na ordem, não no índice.  Isso fecha a pergunta do item ("ordenação ou
recuperação?") com número.

O braço de rerank por LLM **não foi medido**: o endpoint gratuito entrou em 429 + `content`
vazio em sequência e a rodada foi interrompida (o braço `none` completou).  O instrumento
(`scripts/sweep_rerank_live.py`) e a regra de decisão ficam prontos para uma rota paga/pinada.

## E5.4 — juiz nas 40

- Sessão B (01/12, `--resume`, 700 tokens): calibração **9/11**. cal-02 é discordância real do
  juiz (relevância 0,0 onde a âncora espera 1,0); cal-04 era **JSON truncado** em 700 tokens
  (`status=json_invalido`, raw de 638 bytes cortado no meio).
- Sessão C (1200 tokens, 20 s de espaçamento, artefatos `e50-*`): calibração **11/11 ok**.
  No julgamento, **3 das 35 perguntas receberam ao menos uma rubrica (2 delas parciais), 32
  ficaram sem nota**: cinco perguntas
  (q002, q004, q008, q010, q022) esgotaram 3 tentativas com 429/content vazio; o disjuntor abriu
  e as 30 seguintes ficaram `circuito_aberto`. 1.343 s para 5 perguntas.
- Consequência: **G6 continua sendo o n = 20 da sessão A** (calibrada, 29/11), já reportado na
  Etapa 4. A extensão para 40 não fecha nesta janela por indisponibilidade do provedor gratuito —
  "não medido" com causa medida, não um número raspado sem gate.
- A comparação de estabilidade A × C não é possível (só 3 qids com nota nos dois arquivos).

## Custo do passo de busca (medido isolado)

Com encoder falso (sem rede) e 60 perguntas, o passo `hybrid_search` (denso + FTS + RRF) custa
p50 149,2 ms em depth 50 e 159,7 ms em depth 200 (+10 ms, +7%); p95 190,1 → 193,4 ms.
Ou seja: quadruplicar a profundidade não move a agulha de latência neste corpus; o que mudou nos
braços ao vivo foi contenção de máquina, não o índice.

## E5.5 — latência com modelo fixado

Mesma coorte do G5 da Etapa 4 (as 20 primeiras perguntas de `e40-live-40`), agora com
`baidu/ernie-5.5-flash-preview:free` **pinado**, `--no-zdr` e 20 s entre chamadas:

| métrica | valor |
| --- | ---: |
| p50 | **42,6 s** |
| p95 | 134,7 s |
| aceitas pela LLM (13) — p50 | 33,6 s |
| fallback determinístico | **7 / 20** |
| recall@10 | 0,7556 |
| groundedness / lastro / abstenção / emergência | 1,0 / 1,0 / 1,0 / 1,0 |

Por etapa, nas 17 perguntas com trace (`trace.latency_ms`):

| etapa | p50 | p95 |
| --- | ---: | ---: |
| expand | 0,23 ms | 0,47 ms |
| search (embed + denso + FTS + RRF) | 1,36 s | 5,74 s |
| generate | **53,5 s** | 135,2 s |
| verify | 0,34 s | 0,99 s |

As três perguntas de emergência são respondidas sem recuperação e aparecem com ~0 ms; é por isso
que o p50 de 20 é menor que o p50 só das 13 aceitas é 33,6 s (a mediana cai quando os zeros
entram).

Leitura: **o pipeline fora do LLM custa ~1,7 s por pergunta; o tempo é do modelo.** Pinar o
modelo derruba o p50 pela metade em relação ao roteador da Etapa 4 (82,6 s), mas não resolve a
disponibilidade: 7 de 20 respostas caíram no fallback determinístico depois de o provedor esgotar
as tentativas.  O número descreve a rota gratuita, não o piso do sistema; latência com rota paga
segue não medida.

## O que não foi medido (e por quê)

- **Rerank por LLM em `servicos`**: o endpoint gratuito entrou em 429 + `content` vazio em
  sequência e a rodada foi interrompida. O instrumento e a regra de decisão estão prontos
  (`scripts/sweep_rerank_live.py`, `.diag/etapa5/e53/brief.md`).
- **G6 nas 40**: a calibração passa (11/11) mas o julgamento não sobrevive à disponibilidade da
  rota free — 5 perguntas seguidas falharam e o disjuntor abriu. O número válido continua o da
  sessão A (n=20).  Fechar exige rota paga/pinada.
- **Custo em USD**: a rota gratuita não tem preço; nenhuma linha deste relatório mede custo.
- **Latência do pipeline com modelo pago**: a rodada do E5.5 usa a rota gratuita; o p50 medido
  descreve essa rota, não o piso do sistema.
- **G4 (revisão jurídica humana)**: segue pendente desde a Etapa 1; não é executável por agente.

## Comandos e artefatos

```powershell
# profundidade no pipeline de produção (110 respondíveis)
python scripts/sweep_depth.py --depths 50,200
# artefato: data/eval/runs/e50-depth-live.json

# após a correção do ef_search, um braço em 200
python scripts/sweep_depth.py --depths 200
# artefato: data/eval/runs/e50-depth200-efsearch.json

# cópia dos vetores e comparação de índices
python -m src.index.run --path qdrant-copy
python scripts/compare_dense_backends.py --limit 150
# artefato: data/eval/runs/e50-backends-live.json

# diagnóstico de servicos (lê o artefato acima)
python scripts/diagnose_pool.py --artefato data/eval/runs/e50-depth200-efsearch.json

# juiz (não concluiu nesta janela) e latência fixada
python scripts/judge_run.py --sidecar data/eval/runs/e40-live-40.jsonl --as-of 2026-11-29   --model baidu/ernie-5.5-flash-preview:free --no-zdr --require-calibration --max-tokens 1200
python scripts/run_live_eval.py --mode full --qids <20 qids>   --model baidu/ernie-5.5-flash-preview:free --no-zdr --min-interval 20
```

## O que a etapa ensinou

1. **O número de um sweep não é o número da produção.** A profundidade 200 valia +5,45 pp no
   sweep e +2,58 pp no pipeline real, porque o sweep também afrouxava o teto de candidatos.
2. **Índice aproximado tem contrato escondido.** `LIMIT 200` no pgvector devolvia 38; a
   profundidade configurada não chegava ao HNSW. Um teste de unidade não pega isso — a medição
   no banco pega.
3. **Paridade de índice não é paridade de artefato.** Com `ef_search` igualado, pgvector e Qdrant
   devolvem o mesmo top-200; a diferença de 0,30 pp do artefato era truncamento de um lado.
4. **O gargalo de `servicos` é ordem, não busca**: 14 das 22 perguntas têm o ouro no pool e fora
   do top-10. É a primeira evidência direta de que existe espaço para um reranker — e também o
   motivo de não se adotar regra de vocabulário ad-hoc.