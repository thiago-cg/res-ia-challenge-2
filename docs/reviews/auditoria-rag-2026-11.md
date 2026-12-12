# Auditoria das arquiteturas RAG — rodada nov/2026

Base: `data/eval/*.json` (medições do projeto), `data/eval/_pools_150.json`
(rankings brutos, 50 por fonte) e `data/eval/questions_150.jsonl`.
Métricas definidas em [metodologia-avaliacao.md](metodologia-avaliacao.md).
Recálculos offline deste documento reproduzem o `recall@10` registrado em
`sweep_retrieval.json` até a quarta casa decimal nas configurações usadas.

## 0. Como ler os números (limites da evidência)

- **Corte ponta a ponta:** 40 perguntas do split `test` = 35 respondíveis,
  3 fora-do-corpus, 2 de emergência. `dev` e `test` têm 55 cada.
- **Conjunto de recuperação:** 110 perguntas respondíveis, 16 dispositivos-ouro
  distintos.
- **Gabarito pequeno:** cada pergunta espera 1 (33), 2 (55) ou 3 (22) dispositivos.
  Isso define tetos aritméticos (§1).
- **Cortes pareados:** os quatro braços usam as mesmas 40 perguntas, o mesmo
  guardrail de emergência e o mesmo modelo.
- **Latência** foi medida com quatro execuções em paralelo; serve para comparar
  braços, não para prometer produção.

## 1. Tetos aritméticos antes dos limiares

| critério pedido | teto possível neste dataset | veredito do limiar |
| --- | --- | --- |
| Precision@5 ≥ 0,70 | média de \|ouro\|/5 = **0,38**; máximo 0,60 com ouro de 3 | inalcançável |
| Faithfulness ≥ 0,80 (via `groundedness`) | 1,00 nos braços com LLM; **inválido** no extrativo e na LLM pura | limiar aplicável só em A2/A3/A5 |
| Context Precision ≥ 0,75 | mesmo teto de P@5 | inalcançável |
| Context Recall ≥ 0,80 | R@10 medido 0,75–0,78; R@20 0,84–0,86 | alcançável em R@20, não em R@10 |
| Recall@20 ≥ 0,80 | R@20 do pool = 0,85–0,90 | alcançado |
| Answer Relevance, correção, similaridade, ruído | **não medidos** | sem evidência |

## 2. Matriz comparativa

### 2.1 Pipelines ponta a ponta

`R@10` e derivadas: recuperação de dispositivos. `citP`/`citC`: precisão e
cobertura de citação. `ground`: `groundedness` do verificador. `P@5` e `R@20`
offline, mesma fatia (35 respondíveis).

| arquitetura | n | R@10 | RporQ | MRR | NDCG | P@5 | R@20 | citP | citC | ground | abst | emerg | p50 | p95 | status |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| A1 LLM pura (sem RAG) | 40 | 0,000¹ | 0,000¹ | 0,000¹ | 0,000¹ | — | — | 0,000¹ | 0,524 | 0,000¹ | **0,947** | 1,00 | 52 s | 89 s | REPROVADA |
| A2 RAG denso + LLM | 40 | **0,781** | 0,686 | **0,551** | **0,574** | 0,183 | 0,871 | **0,306** | **0,681** | 0,886 | 0,895 | 1,00 | 107 s | 206 s | REPROVADA |
| A3 RAG híbrido + LLM | 40 | 0,752 | 0,629 | 0,521 | 0,547 | **0,194** | 0,871 | 0,254 | 0,619 | 0,886 | 0,895 | 1,00 | 113 s | 203 s | REPROVADA |
| A4 RAG extrativo (sem LLM) | 40 | 0,752 | 0,629 | 0,521 | 0,546 | **0,194** | 0,871 | 0,216 | 0,629 | 0,971² | **0,921** | 1,00 | **66 s** | **74 s** | REPROVADA |
| A5 híbrido (150 perguntas) | 150 | 0,762 | 0,646 | 0,472 | 0,506 | — | — | 0,242 | 0,617 | 0,909 | 0,923 | **0,75** | 25 s | 68 s | REPROVADA |
| A6 oráculo (contexto = ouro) | 20 | 1,000 | 1,000 | 1,000 | 1,000 | — | — | 0,900 | 0,817 | 0,900 | 0,933 | 1,00 | — | 12 s | controle |

¹ por construção: braço sem recuperação não tem recall nem verificação de claim.
² por construção: `claims_supported = [True] * n`; mede "quantas respondíveis
tiveram resposta", não fidelidade.

### 2.2 Estratégias de recuperação (110 respondíveis, recalculado)

| estratégia | R@5 | R@10 | R@20 | R@50 | P@5 | P@10 | MRR | NDCG | completo@10 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| denso, sem teto | 0,538 | **0,776** | 0,859 | **0,905** | 0,206 | 0,147 | 0,475 | **0,513** | **0,682** |
| denso, teto 3/artigo | 0,538 | 0,767 | 0,850 | 0,891 | 0,206 | 0,146 | 0,477 | 0,509 | 0,655 |
| híbrido w0,2, sem teto | **0,544** | 0,771 | 0,852 | **0,905** | **0,209** | **0,146** | 0,473 | 0,509 | 0,655 |
| híbrido w0,2, teto 3 (produção) | 0,544 | 0,762 | 0,838 | 0,886 | **0,209** | 0,145 | 0,474 | 0,506 | 0,636 |
| híbrido w0,2, teto 2 | 0,544 | 0,730 | 0,796 | 0,814 | **0,209** | 0,139 | 0,475 | 0,495 | 0,582 |
| híbrido w0,2, teto 1 | 0,485 | 0,530 | 0,561 | 0,568 | 0,186 | 0,103 | 0,467 | 0,414 | 0,246 |

Nenhuma configuração atinge R@10 ≥ 0,80; todas atingem R@20 ≥ 0,80.

### 2.3 Variações medidas offline (R@10 registrado)

| variação | R@10 | art@10 | MRR | NDCG | completo |
| --- | ---: | ---: | ---: | ---: | ---: |
| expansão por regras determinísticas | **0,758** | 0,830 | 0,474 | 0,504 | 0,627 |
| expansão combo | 0,697 | 0,779 | 0,418 | 0,450 | 0,573 |
| consulta crua (sem expansão) | 0,617 | 0,717 | 0,379 | 0,395 | 0,455 |
| subperguntas (subq) | 0,583 | 0,688 | 0,382 | 0,385 | 0,436 |
| append | 0,562 | 0,689 | 0,376 | 0,382 | 0,382 |
| HyDE | 0,558 | 0,658 | 0,352 | 0,365 | 0,364 |
| reescrita por LLM (rewrite) | 0,539 | 0,653 | 0,355 | 0,353 | 0,364 |
| reranker cosseno | 0,583 | 0,806 | 0,302 | 0,344 | 0,373 |
| reranker LLM | 0,561 | **0,873** | **0,519** | 0,489 | 0,427 |
| índice D2Q, denso | 0,562 | 0,674 | 0,317 | 0,349 | 0,436 |
| índice D2Q, híbrido teto 3 | 0,636 | 0,688 | 0,386 | 0,422 | 0,573 |
| lexical (FTS), expandido | 0,414 | 0,477 | 0,266 | 0,287 | 0,291 |
| lexical (FTS), cru | 0,205 | 0,265 | 0,109 | 0,127 | 0,155 |

## 3. Diagnóstico por arquitetura

### A1 — LLM pura: o conhecimento existe, a prova não

- **Pontos fortes.** Melhor abstenção (0,947) e a menor latência (p50 52 s).
  Em `acao_penal` cita o dispositivo-ouro em 100% dos casos, sem recuperar nada:
  conhece a Súmula 542.
- **Falhas medidas.** 286 citações, **10,5% apontam para ids inexistentes**;
  20 das 38 respostas têm ao menos uma citação inválida; 10 respostas não
  acertam nenhum dispositivo do ouro. Precisão contra o ouro: 0,087.
  Cobertura em `prazo`: 0,07.
- **Padrão.** P3 (métricas da camada de recuperação são "0 por construção";
  o que parece bom não é medido) + P7 (inválida) + conhecimento paramétrico
  correto no comum, errado no específico (Lei 15.438/2026, prazos).
- **Exemplo do log.** `pure_log` q010: 10 citações, 8 válidas —
  `lmp/art7/inc2` e `lmp/art7/inc5` não existem como dispositivos indexados.

### A2 — RAG denso: melhor pipeline, quebrado em três pontos distintos

- **Pontos fortes.** Melhor R@10 (0,781), MRR (0,551), NDCG (0,574) e a melhor
  cobertura de citação (0,681). Em `medida_protetiva`, recuperação e citação
  empatam em 0,85 — quando o dispositivo entra no top-5, ele é citado.
- **Falhas.** R@10 abaixo de 0,80; `recall_per_question` 0,686; citação 0,306
  (teto ~0,31); p95 206 s (25× o limiar).
- **Padrões.**
  **P1** em `medida_protetiva`: q046 tem `lmp/art19/par5` na posição 1 e
  `par6` na **25**; q044 em 1 e 15; q048 em 1 e 10. O par recuperado pela
  metade.
  **P5** em `prazo`: R@10 0,87 mas citação 0,47 — em q022/q024/q028/q030 os
  três dispositivos-ouro estão nas posições 1 a 5 do pool e a resposta ainda
  falha por não citar todos.
  **P3/índice** em `acao_penal`: `stj-sum-542` **não aparece em nenhum pool**
  (q032, q036, q038), embora exista no corpus — a LLM pura o cita e o
  `repo.get_current_version_id` o reconhece. Não é ranking: é indexação.
- **Exemplo do log.** q026: ouro em 9, 10 e 14 no pool expandido — o terceiro
  dispositivo cai fora do top-10 e a pergunta falha por cobertura parcial.

### A3 — RAG híbrido: o braço lexical não paga o próprio custo

- **Pontos fortes.** P@5 marginalmente maior (0,194 vs 0,183) e R@20 igual.
- **Falhas.** R@10 0,752, 3 pontos abaixo do denso na mesma fatia; citação 0,254.
- **Padrão P15.** O FTS não contribui com **nenhum** dispositivo-ouro exclusivo
  nos 35 respondíveis (o denso contribui com 31). Três perguntas falham **só**
  no híbrido: q006, q074, q076. O peso lexical 0,2 reordena o topo sem trazer
  candidato novo.
- **Exemplo do log.** `sweep_retrieval`: `hybrid__w1__expanded` R@10 0,576
  contra `dense__expanded` 0,776 — quanto mais peso lexical, pior.

### A4 — RAG extrativo: fidelidade perfeita, resposta inexistente

- **Pontos fortes.** A menor latência entre os braços com RAG (66 s), a melhor
  cobertura em `prazo` (0,80 contra 0,47 do denso) e groundedness 0,971².
- **Falhas.** Precisão de citação 0,216 — despeja todo dispositivo recuperado.
  Não responde: devolve trechos. Sem resposta, relevância e correção não têm
  o que medir.
- **Padrão P7** (a métrica de fidelidade é tautológica) e **P6** invertido:
  o braço com maior groundedness é o que menos responde.
- **Exemplo do log.** `prazo`: cobertura 0,80 no extrativo contra 0,47 no
  denso prova que o dispositivo **está** no contexto e que o modelo é quem
  deixa de citá-lo.

### A5 — Híbrido em 150 perguntas: a falha de segurança aparece

- **Números.** R@10 0,762, citação 0,617, groundedness 0,909, abstenção 0,923,
  **emergency_routing 0,75**, p95 68 s.
- **Padrão novo (P12-safety).** Cinco dos 20 casos de emergência não receberam
  o bloco de emergência. No braço de 40 perguntas a métrica era 1,00 com n=2 —
  ruído. Este é o único defeito da lista que pode causar dano direto.
- **Exemplo do log.** `benchmark_e2e_hybrid.json`: `emergency_routing=0,7500 <
  1,0000` na lista de `threshold_failures`.

### A6 — Oráculo: o teto da geração

Com o gabarito injetado como contexto, ainda assim: citação 0,900,
cobertura 0,817, groundedness 0,900, p95 12 s. Nenhum limiar de citação
(0,95) ou fidelidade (0,95) é alcançável nem com contexto perfeito. O gargalo
da geração é real, mas menor que o da recuperação — e os limiares atuais
reprovam até o oráculo.

## 4. Veredito

**Nenhuma arquitetura está aprovada.** O melhor candidato é **A2 (RAG denso)**:
lidera recall, MRR, NDCG e cobertura de citação na comparação pareada. O híbrido
não se justifica (P15); o extrativo é uma referência, não um produto; a LLM pura
não tem lastro.

Três defeitos independentes, cada um com dono diferente:

1. **Indexação** — `stj-sum-542` inexistente no pool (3 perguntas).

   > **Correção de 2026-11-25 — aditiva; a conclusão original fica como registro.** A RCA
   > ([rca-stj-sum-542.md](rca-stj-sum-542.md)) mostrou que a causa **não é indexação**: o
   > dispositivo está vigente e indexado, aparece em **7 das 11** perguntas de ouro (todas com
   > posto ≤ 6) e **nunca em 4** (q032, q036, q038, q039); chega a **rank 1** no denso
   > expandido (q034, q035, q037) e no FTS expandido (q002, q031). O que falta é vocabulário
   > de consulta: a regra de expansão só dispara com `denunci*`.
2. **Seleção/profundidade** — irmãos de artigo em posições 10–25.
3. **Geração** — citação parcial com contexto correto (prazo) e 5 casos de
   emergência sem roteamento.

## 5. Plano de ação priorizado

### Ingestão / recuperação

| # | intervenção | evidência | impacto esperado |
| --- | --- | --- | --- |
| R1 | diagnosticar e reindexar `stj-sum-542` (norma curta; contexto determinístico pode dominar o embedding) | 3/4 falhas de `acao_penal` com o dispositivo fora de todos os pools | categoria 0,33 → ~0,83 |
| R2 | subir profundidade para 20–30 e reranker só sobre o par irmão (`par5`/`par6`) | q044/q046/q048/q050 com o segundo dispositivo em 10–25 | +4 perguntas no corte |
| R3 | desligar o braço lexical (peso 0) | 0 ouros exclusivos do FTS; 3 perguntas falham só no híbrido | +3 p.p. de R@10 |
| R4 | manter expansão por regras; descartar HyDE, rewrite e subq | 0,758 vs 0,539–0,583 | já aplicado |
| R5 | não adotar D2Q nem reranker cosseno/LLM | 0,562 / 0,583 / 0,561 contra 0,776 | evita regressão |
| R6 | auditar os 4 ouros ausentes dos pools | q032/q036/q038/q078 | corrige rótulo ou índice |

### Geração

| # | intervenção | evidência | impacto esperado |
| --- | --- | --- | --- |
| G1 | exigir citação de **cada** dispositivo do contexto que sustenta a resposta | `prazo`: R@10 0,87 e citação 0,47 | +0,34 de cobertura |
| G2 | corrigir o roteamento de emergência | 0,75 em 150 perguntas | risco de dano direto |
| G3 | separar `citation_groundedness` de `gold_citation_share` | oráculo 0,90 < 0,95 | métrica deixa de reprovar o correto |
| G4 | verificação por claim com juiz semântico em amostra | groundedness 0,886 vs oráculo 0,90 | fecha o teto do verificador |
| G5 | arquitetura de latência (streaming, cache, modelo menor na 1ª passada) | p95 206 s vs 8 s | único caminho para produção |
| G6 | medir relevância e correção contra `resposta_esperada` | campo existe e nunca é usado | 3 gates hoje sem evidência |

**Ordem de execução.** G2 (segurança) → R1 (indexação) → G1 (citação) →
R2/R3 (profundidade/fusão) → G3/G6 (métricas) → G5 (latência).

**Domínio jurídico.** Os patamares pedidos (0,80) são frouxos para orientação a
vítima: fidelidade e lastro de citação deveriam ser 1,00 com reprovação
automática, não média; e a abstenção, medida em precisão e recall separados.
Com os números atuais (groundedness 0,886; 10,5% de citações inexistentes na
LLM pura), o sistema não é defensável em produção jurídica.

## 6. O que a análise não pode afirmar

- Relevância da resposta, correção factual e similaridade semântica não foram
  medidas; nenhuma aprovação pode depender delas.
- `citation_precision` mede aderência ao gabarito, não lastro no contexto.
- A diferença denso × híbrido (0,781 × 0,752) está dentro do erro amostral
  (~0,06 em 35 perguntas): é empate, não vitória.
- Latência medida em paralelo não estima produção.
