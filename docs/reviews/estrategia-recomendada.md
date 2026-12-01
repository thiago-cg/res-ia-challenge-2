# Estratégia recomendada (canônica)

Esta é a página única da estratégia de recuperação. Quem for mudar um destes
valores deve ler as seções "Por quê" e "Como revalidar" abaixo.
Evidência completa em [benchmark-consolidado.md](benchmark-consolidado.md);
raciocínio em [decisoes-benchmark-2026-11.md](decisoes-benchmark-2026-11.md).

## Decisão

| camada | valor | onde |
| --- | --- | --- |
| Unidade indexada | dispositivo (`device_id`) | `src/index/chunk.py` |
| Texto indexado | `contexto` determinístico + `texto_literal` | `src/index/chunk.py` |
| Caminho | `retrieval_path=fallback` | `src/config.py` |
| Denso | Qdrant, `qwen3-embedding-8b` 4096d, cosseno, float16 | `src/index/qdrant.py` |
| Lexical | Postgres FTS, escore por IDF | `src/index/pgvector.py` |
| Fusão | RRF, `k`=60, peso lexical **0,2** | `src/retrieve/hybrid.py` |
| Profundidade por fonte | **200** por subpergunta (`search_depth`) | `src/config.py` |
| Expansão de consulta | regras determinísticas, **ligada** | `src/retrieve/query.py` |
| Teto por artigo | **3**, preservando a ordem global | `src/retrieve/expand.py` |
| Reranker | **desligado** | `src/retrieve/llm_rerank.py` |
| Reescrita por LLM | **desligada** | `src/retrieve/query.py` |
| Risco/emergência | classificador determinístico, 3 camadas | `src/safety/risk.py` |
| Verificação | determinística, sem LLM juiz | `src/generate/verify.py` |

Valores em `Settings()`: `hybrid_lexical_weight=0.2`,
`max_devices_per_article=3`, `rerank_provider="none"`,
`query_expansion=True`, `query_rewrite="none"`, `llm_max_tokens=0`,
`search_depth=200`.
Estão travados por [tests/unit/test_recommended_strategy.py](../../tests/unit/test_recommended_strategy.py).

## Por quê

### O topo da tabela é empate, então o desempate não é acurácia

| configuração | recall@10 |
| --- | ---: |
| denso, sem teto | 0,776 |
| híbrido, sem teto | 0,771 |
| denso, teto 3, ordem preservada | 0,767 |
| **híbrido, teto 3, ordem preservada (escolhida)** | **0,762** |

Com 110 perguntas, o erro-padrão de uma proporção em torno de 0,77 é da ordem de
3 a 4 pontos (aproximação binomial; o valor real é menor porque o recall é média
de frações por pergunta). A distância de 1,4 ponto entre a primeira e a quarta
configuração é ruído, não sinal. Já as decisões que importam estão a 3 ou 5
erros-padrão de distância:

| mudança | efeito | magnitude |
| --- | ---: | ---: |
| dedupe preservando a ordem | +11,4 pts | ~3x |
| expansão determinística | +13 pts | ~3,5x |
| doc2query | −21 pts | ~5x |
| reescrita por LLM | −22 pts | ~5x |
| reranker LLM (contrato por dispositivo) | −20 pts | ~5x |

### Profundidade: 50 era herança, não decisão

O limite por fonte nunca foi medido até a Etapa 4; o 50 vinha do desenho
inicial. Com o índice real, 55 respondíveis do split `test` e teto por artigo
3:

| braço | recall@10 | article@10 | completo@10 | MRR | p50 |
| --- | ---: | ---: | ---: | ---: | ---: |
| d50 c3 (sweep; `max_candidates=50`, não era a produção) | 0,6273 | 0,7455 | 0,4727 | 0,4247 | 1,63 s |
| **d200 c3 (novo default)** | **0,6818** | **0,7818** | 0,5455 | 0,4053 | 1,71 s |
| d200 c8 | 0,6727 | 0,7636 | **0,5636** | 0,3901 | 1,56 s |
| d50 c8 | 0,6424 | 0,7515 | 0,4909 | 0,4250 | 1,57 s |

Comparação pareada por pergunta: **+5,45 pp** de recall@10 (IC95 [+0,91;
+10,91]; 5 ganhos, 0 perdas; McNemar exato p = 0,0625 com n = 55 — a leitura
honesta é "o IC da média exclui zero", não "p < 0,05"). O teto por artigo não
muda o veredito: d200 c8 é 1 ponto abaixo de d200 c3, dentro do ruído.

Ressalva medida (E5.1b): no sweep cada braço passou `max_candidates=depth`; a produção mantém
150. Rodando o pipeline de produção nas **110 respondíveis das 150 perguntas**, depth 200 dá
**0,6470** contra **0,6212** em 50: **+2,58 pp** (IC95 [+0,76; +4,85]; 6 ganhos, 0 perdas;
McNemar exato p = 0,03125). No recorte do split `test` (55 respondíveis, a coorte do sweep) o
efeito é +3,33 pp (0,6697 vs 0,6364) e no `dev`, +1,82 pp. O ganho de produção é menor que os
+5,45 pp do sweep porque o teto de 150 candidatos come parte dele — o sweep media profundidade
× `max_candidates`. Evidência: `data/eval/runs/e50-depth-live.json`
(`python scripts/sweep_depth.py --depths 50,200`).

O valor vive em `Settings.search_depth=200` e chega ao runtime por
`src/services/retrieval.py`; `hybrid_search(per_search_limit=...)` corta as
duas pernas (densa e lexical) nesse limite. O default da função continua
`PER_SEARCH_LIMIT = 50` de propósito: chamadas e replays escritos antes desta
decisão reproduzem a profundidade em que foram medidos. Ressalva: como o default
é argumento vinculado no `def`, monkeypatchar `hybrid.PER_SEARCH_LIMIT` já não
muda o resultado — quem quiser outra profundidade passa `per_search_limit`.
O caminho `target` não usa o campo (segue em `TARGET_BM25_LIMIT = 100`) — o
ganho é do caminho híbrido.

O pgvector não entrega o `LIMIT` sozinho: a varredura HNSW para em `hnsw.ef_search`
(default 40) e `dense_search(limit=200)` devolvia ~38 linhas. Desde o E5.1c a busca
densa eleva o GUC a `max(40, min(limit, 1000))`; medido nas 110 respondíveis, isso
não muda o recall@10 (0,6470) mas corrige o pool (denso@50 0,90 → 0,9273).

Revalidar com o stack de pé e o índice real:

```powershell
python scripts/sweep_depth.py --depths 50,200 --split test --limit 75
# artefato: data/eval/runs/depth-live.json
# Roda o pipeline de produção (max_candidates=150): mede a combinação que roda
# de fato e NÃO reproduz a tabela acima, cujos braços passaram max_candidates=depth.
```

### Os três desempates que a métrica não vê

1. **Degradação graciosa.** A perna lexical entrega **0,414 sozinha**. Se o
   provedor de embedding cair, o sistema continua respondendo. O denso puro
   devolve zero. Nesta rodada o provedor caiu de fato.
2. **Contexto limitado.** Sem teto, os dez slots podem ser preenchidos por
   parágrafos do mesmo artigo. Com teto 3, a resposta mostra diversidade de
   normas, que é o que a usuária precisa ler.
3. **Determinismo.** Nenhum LLM no caminho da consulta: mesma pergunta, mesma
   recuperação, auditável. Isso é requisito de LGPD/auditoria do projeto, não
   preferência estética.

### A tese

> Tudo que adiciona julgamento de LLM no laço perdeu. Tudo que adiciona
> estrutura determinística da lei ganhou.

Ganharam: vocabulário jurídico curado na consulta, hierarquia legal no chunk,
preservação de ordem no dedupe, teto por artigo, filtro de vigência.
Perderam: reescrita por LLM (−22), HyDE (−20), subperguntas (−18), acréscimo de
termos (−20), reranker LLM (−20), doc2query (−21), contexto enriquecido (−10).

A explicação não é "LLM é ruim". É que o modelo **substitui** a pergunta da
vítima por vocabulário jurídico genérico, apagando o detalhe que discriminava o
artigo; as regras curadas **acrescentam** a ela.

## Onde a resposta muda: o contrato de citação

| contrato | melhor estratégia | métrica |
| --- | --- | --- |
| **dispositivo (atual)** | híbrida, sem reranker | dispositivo@10 0,762 |
| artigo | híbrida **com reranker LLM** | artigo@10 **0,873**, MRR 0,519 |

O reranker LLM acerta mais o artigo que qualquer outra configuração e cita a
linha do artigo em vez do parágrafo. Se o contrato migrar para citação por
artigo, ele passa a ser a escolha certa — mas as duas coisas têm de mudar
juntas, senão o recall por dispositivo cai 20 pontos.

## O que não fazer

Reindexação para doc2query · chunking semântico ou dinâmico · reescrita, HyDE ou
subperguntas por LLM · reranker com contrato por dispositivo · peso lexical alto
(1,0 derruba para 0,576) · enriquecimento volumétrico do chunk · LLM juiz ligado
por padrão (derrubou o `groundedness` para 0,100 numa rodada anterior por
truncamento de JSON) · voltar a profundidade 50 no caminho híbrido (−5,45 pts
de recall@10; 50 sobrevive só como default histórico de chamadas antigas).

## Como revalidar

```powershell
# 0. profundidade do pool × teto por artigo, ao vivo
python scripts/sweep_depth.py --depths 50,200

# 1. recuperação: todas as famílias, uma passada de embedding só
python scripts/sweep_retrieval.py --database-url $env:DATABASE_URL --qdrant-url $env:QDRANT_URL

# 2. consulta e reranking com o provedor fixo
python scripts/sweep_llm.py    --database-url $env:DATABASE_URL --qdrant-url $env:QDRANT_URL
python scripts/sweep_rerank.py --database-url $env:DATABASE_URL --qdrant-url $env:QDRANT_URL

# 3. ponta a ponta
python scripts/benchmark_e2e.py --database-url $env:DATABASE_URL --qdrant-url $env:QDRANT_URL
```

Os resultados ficam em `data/eval/sweep_*.json` e `data/eval/benchmark_e2e_*.json`.
Se um número mudar além do ruído, atualize esta página no mesmo commit.

## Limites

As 110 perguntas respondíveis compartilham **16 dispositivos-ouro em 15
artigos**; o número compara estratégias entre si e não mede cobertura de tema.
Não há avaliação humana. `citation_precision` mede aderência ao gabarito, não
alucinação ([detalhe](metodologia-avaliacao.md)). A profundidade 200 foi medida
em 55 respondíveis do split `test` (não nas 110), com McNemar limítrofe: o que
a sustenta é o IC da diferença pareada, não um p-valor abaixo de 0,05.
