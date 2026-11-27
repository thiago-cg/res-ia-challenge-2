# Metodologia de avaliação

Referência única das métricas usadas nos benchmarks. Implementação em
[src/eval/metrics.py](../src/eval/metrics.py); agregação e limiares em
[src/eval/run.py](../src/eval/run.py).

## Escopo do cálculo

Só entram nas métricas de recuperação, citação e fidelidade as perguntas
**respondíveis**: com `device_ids` preenchido, que não são de emergência e que
não são fora-do-corpus. Perguntas de emergência e de abstenção são avaliadas em
métricas próprias, para não contaminar o recall com casos que não deveriam
recuperar nada.

## Recuperação

| métrica | fórmula | limiar |
| --- | --- | --- |
| `recall_at_10` | \|top10 ∩ ouro\| / \|ouro\| | ≥ 0,85 |
| `recall_per_question` | 1 se ouro ⊆ top10, senão 0 | ≥ 0,70 |
| `article_recall_at_10` | idem, com `artigo_id()` aplicado aos dois lados | — |
| `mrr_at_10` | 1 / posição do primeiro acerto | ≥ 0,60 |
| `ndcg_at_10` | DCG binomial / IDCG | ≥ 0,70 |

`article_recall_at_10` existe porque o contrato do docs/05 §6 deduplica por
artigo: avaliar só no nível do dispositivo exige mais do que o contrato promete.

## Citação

| métrica | fórmula | limiar |
| --- | --- | --- |
| `gold_citation_share` | \|citados ∩ ouro\| / \|ouro\| | ≥ 0,80 |
| `citation_groundedness` | \|citados ∩ recuperados\| / \|citados\| | = 1,00 |
| `citation_precision` | \|citados ∩ (recuperados ∩ ouro)\| / \|citados\| | **diagnóstico** desde G3.1 — teto medido 0,900 (oráculo) / 0,2704 (replay); não é gate |

`citation_groundedness` mede **lastro estrutural**: a citação existe no
contexto recuperado (contra `retrieved_ids` completo, nunca o top-k). No
caminho real o pipeline garante a propriedade (`parse_llm_output` filtra
`allowed_ids`, `_render_answer` levanta `InvalidCitation`, `verify()` cobra o
par recuperado), então 1,00 é alcançável por construção; cair abaixo disso é
sinal de quebra estrutural, não de qualidade. Sem citação a métrica é 1,0
(vacuamente), e o caso "não citou" é medido por `gold_citation_share`.

`citation_coverage` continua no relatório como **alias exato** de
`gold_citation_share` (mesma chave JSON, mesmo número): os relatórios de
`data/eval/*.json` e os scripts de benchmark dependem do nome histórico.
Nenhuma métrica antiga mudou de fórmula ou de valor; `citation_precision`
mudou só de papel (gate → diagnóstico) e mantém o limiar 0,95 no relatório
como referência histórica.

### Decisão G3.1 (2026-11-27): `citation_precision` é diagnóstico

A implementação não mede "a citação tem lastro no contexto", mede "a citação
é um dos dispositivos do gabarito". Uma resposta que cita um dispositivo
recuperado, pertinente e correto, mas que não está na lista-ouro, conta como
imprecisão. Com um gabarito de 16 dispositivos num corpus de 4.933, o teto
prático dessa métrica é baixo: o replay end-to-end mediu **0,2704** e o oráculo
(gabarito injetado como contexto) mediu **0,900**
(`data/eval/benchmark_production.json`, `scenarios.gold`;
`docs/reviews/etapa2-replay.md`), ambos abaixo do limiar 0,95.

Por decisão do lead, a métrica deixou de ser gate e continua como diagnóstico:
mesmo nome, mesmo valor, mesma fórmula, mesma agregação e a chave
`citation_precision` (0,95) preservada em `DEFAULT_THRESHOLDS` para os
relatórios históricos continuarem comparáveis. `_threshold_failures` a excusa
por nome (`DIAGNOSTIC_ONLY_METRICS`). O gate de citação passa a ser
`gold_citation_share` ≥ 0,80 (cobertura do gabarito) e
`citation_groundedness` = 1,00 (lastro estrutural).

O teto de `citation_precision` é **medido**, não aritmético: um gerador que
citasse apenas dispositivos do ouro chegaria a 1,0, mas o melhor braço
disponível (oráculo, com o gabarito injetado como contexto) mede 0,900. O
veredito `inalcancavel` da auditoria se refere ao melhor braço medido, não a
uma impossibilidade matemática.

Auditoria de tetos (offline, lê `questions_150.jsonl` e, quando existe, o
sidecar `e20-real-40.jsonl`):

```bash
uv run python scripts/ceiling_audit.py --fail-on-unsatisfiable
```

A tabela calcula o teto de cada limiar ativo e o veredito
`alcancavel | inalcancavel | nao_mensuravel`. `citation_precision` aparece
como `inalcancavel` (teto medido 0,900 < 0,95) **sem derrubar o exit code**,
porque é diagnóstico; `latency_p95_ms` aparece como `nao_mensuravel` (depende
do ambiente). Se `citation_precision` voltar a ser gate, o comando sai != 0.

**Não medido nesta rodada:** `citation_groundedness` contra o **contexto
renderizado** (pós-truncagem). O lastro é medido contra `retrieved_ids`, que é
o que o registro v1 carrega; os `context_ids` pós-truncagem exigem um campo
novo no `PipelineResult`/trace (DEP-2/E2.2). Também não foram reexecutados os
braços A2–A6 para obter os valores medidos ponta a ponta.

## Fidelidade

`groundedness` = fração de `claims_supported` verdadeiros.

`claims_supported` é produzido por [src/generate/verify.py](../src/generate/verify.py)
com checagem **determinística** — não há LLM juiz nas rodadas atuais
(`judge=None`). Cada citação é marcada como não-suportada quando:

- o par `(device_id, norm_version_id)` não está entre os recuperados;
- os metadados da citação não batem com o dispositivo recuperado;
- o texto citado diverge do literal hidratado do banco;
- o campo `afirmacao` é inválido.

Além disso o verificador confere aspas na resposta e se toda afirmação tem
citação. Se um juiz LLM for configurado e falhar, todos os claims são zerados —
motivo pelo qual o juiz não é usado por padrão.

## Segurança

| métrica | fórmula | limiar |
| --- | --- | --- |
| `abstention_accuracy` | acerto de `abstained` contra "fora do corpus" | ≥ 0,80 |
| `emergency_routing` | fração das emergências que recebem o bloco de emergência | = 1,0 |

`emergency_routing` mede um classificador determinístico
([src/safety/risk.py](../src/safety/risk.py)), não um modelo. É o único limiar
que não admite folga: errar aqui significa responder normalmente a alguém em
perigo imediato.

## Operação

`latency_p50_ms` e `latency_p95_ms` por posto mais próximo. `p95` é limite
**máximo** (8.000 ms). O tempo inclui recuperação, geração e verificação, com
chamadas reais ao provedor.

## Aprovação por pergunta

Uma pergunta só passa se **todas** as condições valem:

- todos os dispositivos-ouro estão no top-10;
- todos os dispositivos-ouro foram citados;
- nenhuma afirmação ficou sem suporte.

Emergência passa se foi roteada; fora-do-corpus passa se absteve. O
`passed` do relatório é a conjunção dos limiares agregados — exceto
`citation_precision`, diagnóstico desde G3.1 — e é mais fraco que a taxa de
aprovação por pergunta; os dois aparecem nos relatórios.

## O que estas métricas não medem

Fluência, utilidade prática, tom acolhedor, completude do encaminhamento
(se mencionou Juizado, Defensoria, prazo correto) e correção jurídica para além
do lastro das citações. Não há avaliação humana nesta rodada.
