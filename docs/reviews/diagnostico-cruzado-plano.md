# Diagnóstico cruzado de causa raiz — plano de brainstorming

Documento de trabalho. Complementa [metodologia-avaliacao.md](metodologia-avaliacao.md)
(definição das métricas), [benchmark-consolidado.md](benchmark-consolidado.md)
(números por estratégia) e [decisoes-benchmark-2026-11.md](decisoes-benchmark-2026-11.md)
(por que cada decisão foi tomada).

**Tese deste documento.** Uma métrica isolada não é evidência: ela é um sintoma
com vários diagnósticos possíveis. O que separa "chunking ruim" de "top_k
curto", ou "alucinação" de "métrica enviesada", é o *par* de métricas — e,
quando o par empata, um teste discriminante barato. O catálogo abaixo existe
para que a pergunta "qual é a causa raiz?" tenha uma resposta auditável, não
uma narrativa.

---

## 1. O que já é medido, o que cada sinal realmente detecta

| sinal | onde nasce | detecta | cegueira |
| --- | --- | --- | --- |
| `recall_at_10` | `src/eval/run.py` | ouro dentro do top-10 | ignora relevante-não-ouro; ouro tem 16 dispositivos |
| `recall_per_question` | idem | ouro **inteiro** no top-10 | idem |
| `article_recall_at_10` | idem | ouro no nível do artigo | esconde granularidade (inciso errado passa) |
| `mrr_at_10` | idem | posição do **primeiro** acerto | não vê os irmãos faltando |
| `ndcg_at_10` | idem | ganho acumulado com posição | binário; não distingue "achou tarde" de "faltou" |
| `citation_precision` | idem | citação ∈ (recuperado ∩ ouro) | **é aderência ao gabarito, não lastro no contexto** |
| `citation_coverage` | idem | fração do ouro citada | não vê citação correta fora do ouro |
| `groundedness` | `verify()` determinístico | fração de claims com lastro | verificador lexical; aceita claim semanticamente errado com vocabulário igual |
| `abstention_accuracy` | idem | acerto da decisão de abster | acurácia, não precisão/recall da abstenção |
| `emergency_routing` | idem | bloco de emergência emitido | saturado: n=2 no corte de 40 |
| latência p50/p95 | harness | tempo ponta a ponta | não decompõe etapa; mede com 4 braços em paralelo |
| pools dense/fts | `_pools_150.json` | rankings brutos, 50 por fonte | não inclui fusão nem teto por artigo |

**O que não existe hoje:** precisão/recall de contexto no estilo RAGAS,
relevância de contexto, sensibilidade a ruído, similaridade semântica,
correção factual contra `resposta_esperada` (o campo existe em todas as 150
perguntas e nunca é usado), relevância da resposta e faithfulness semântica.
Quatro das dez métricas de geração pedidas numa auditoria formal não são
coletadas — e as seis de recuperação existem só parcialmente.

---

## 2. Tetos aritméticos: métricas que não podem atingir o limiar

Antes de chamar qualquer braço de "reprovado", é preciso saber se o limiar é
alcançável **neste** dataset.

- **Precision@5 ≥ 0,70 é impossível.** Cada pergunta espera 1, 2 ou 3
  dispositivos (33/55/22 das 110 respondíveis). Com ouro de tamanho 3, o
  máximo de P@5 é 3/5 = 0,60; com ouro de tamanho 1, 0,20. O teto médio é
  **0,38**. Reprovamos um sistema por não cruzar um número que a construção do
  gabarito proíbe.
- **citation_precision ≥ 0,95 é inalcançável.** A métrica mede pertencimento a
  um gabarito de 16 dispositivos num corpus de 4.959. O teto prático medido
  fica abaixo de 0,31. O próprio [metodologia-avaliacao.md](metodologia-avaliacao.md)
  registra o problema e propõe separar `citation_groundedness` (citado ⊆
  recuperado) de `gold_citation_share`.
- **groundedness = 1,0 por construção** no braço extrativo (`claims_supported`
  é `[True]*n`). O 0,971 medido só não é 1,0 porque perguntas respondíveis que
  abstêm entram com zero. A métrica deixa de medir fidelidade e passa a medir
  "quantas respondíveis tiveram resposta".
- **groundedness = 0 por construção** na LLM pura (nenhum claim é verificado).
  Comparar 0,000 com 0,886 é comparar "não medido" com "medido".
- **emergency_routing = 1,0** com n=2 é ruído, não evidência.

Regra prática: todo limiar precisa ser testado contra o teto do dataset antes
de virar gate. Limiar acima do teto não reprova o sistema, reprova a métrica.

---

## 3. O funil de atrito (números reais, corte test[0:40] = 35 respondíveis)

| etapa | métrica | valor | perda atribuível |
| --- | --- | --- | --- |
| índice + pool denso (expansão ligada, 50) | R@50 | **0,900** | 10% inalcançável por indexação/expansão |
| idem, top-20 | R@20 | **0,886** | — |
| idem, top-10 | R@10 | **0,848** | — |
| idem, "completo" (ouro ⊆ top-10) | completo@10 | **0,771** | — |
| pipeline denso (fusão, teto 3/artigo, top_k) | recall@10 | **0,781** | −0,119 de seleção/fusão |
| idem | recall_per_question | **0,686** | −0,085 de cobertura completa |
| resposta citada | citation_coverage | **0,681** | −0,100 de geração/atribuição |

Três perguntas (q032, q036, q038) não têm o ouro em **nenhum** pool, nem com
expansão: é problema de índice ou de rótulo, não de ranking. Doze das 17
perguntas que falham no braço denso falham também no híbrido e no extrativo —
ou seja, a falha não está no gerador.

O funil é o artefato central: cada degrau responde "quem perdeu este ouro?".

---

## 4. Catálogo de padrões de diagnóstico

Os três padrões clássicos (P1–P3) ficam; os demais são cruzamentos que este
projeto já tem dados para separar ou que precisam de instrumentação mínima.

| # | assinatura | hipótese | teste discriminante | dono |
| --- | --- | --- | --- | --- |
| **P1** | precision alta + recall baixo | chunking fragmentado ou `top_k` curto | R@50 do pool vs R@10 do pipeline: pool alto e pipeline baixo ⇒ seleção; pool baixo ⇒ indexação | recuperação |
| **P2** | faithfulness baixa + recall alto | geração ignora/alucina | entre perguntas com ouro no contexto, taxa de claim não suportado e de regeneração | geração |
| **P3** | tudo alto + resposta errada | índice velho, rótulo errado ou métrica cega | o device-ouro existe na versão vigente? a `resposta_esperada` cita outra norma? hash do corpus mudou? | dados/avaliação |
| **P4** | artigo@10 ≫ device@10 | granularidade/dedupe por artigo | razão artigo/dispositivo; posição dos irmãos do mesmo artigo | recuperação |
| **P5** | recall alto + citation_coverage baixo | "tem no contexto, mas não cita" | para cada pergunta, o ouro recuperado ∩ citado; a resposta menciona o dispositivo sem citá-lo? | geração |
| **P6** | citation_coverage alta + correção factual baixa | citação decorativa (cita e erra) | NLI claim × texto do dispositivo citado | geração/métrica |
| **P7** | groundedness alta + faithfulness semântica baixa | verificador lexical aprova o que um juiz semântico reprova | concordância κ entre verificador e juiz numa amostra de 40 | métrica |
| **P8** | abstention_accuracy alta + abstenção em respondíveis > 0 | abstenção defensiva | matriz 2×2 abstenção (respondível × fora-do-corpus) | geração |
| **P9** | MRR ≫ NDCG (ou o inverso) | ordenação boa com cobertura ruim (ou vice-versa) | NDCG estratificado por \|ouro\|; MRR só enxerga o primeiro acerto | recuperação |
| **P10** | dev ≫ test | overfit de tuning | mesma configuração nos dois splits, com bootstrap pareado | avaliação |
| **P11** | uma categoria muito abaixo da média | vocabulário/expansão de consulta | recall por regra de expansão; contribuição lexical exclusiva | recuperação |
| **P12** | p95 ≫ limiar com métricas boas | risco operacional, não de qualidade | decomposição de latência por etapa; concorrência real | operação |
| **P13** | erro de schema/rejeição > 0 | confiabilidade de formato | contagem de `LLMOutputError` / `parse_error` | geração |
| **P14** | diferença reportada + IC95 cruza zero | ruído amostral | bootstrap pareado por pergunta; McNemar para passa/falha | avaliação |
| **P15** | híbrido ≈ denso (ou pior) | fonte lexical decorativa | golds exclusivos por fonte: quantos o FTS acha que o denso não acha | recuperação |

### Exemplos que o dataset atual já separa

- **P5 real.** Categoria `prazo`: recall 0,87 e cobertura de citação 0,47 no
  braço denso. O dispositivo do prazo **está** no contexto e não é citado —
  é falha de atribuição na geração, não de recuperação. No braço extrativo,
  que despeja o literal, a cobertura sobe para 0,80.
- **P11 real.** `acao_penal` tem recall 0,33 nos três braços com RAG, contra
  0,78 global. A LLM pura cita o dispositivo-ouro dessa categoria em 100% dos
  casos (cobertura 1,00, sem recuperação). O conhecimento existe no modelo e
  não chega ao contexto — gargalo de vocabulário/expansão, inequívoco.
- **P15 real.** O FTS não contribui com **nenhum** dispositivo-ouro exclusivo
  nos 35 respondíveis (o denso contribui com 31). O peso lexical 0,2 não
  adiciona recall: o híbrido mede 0,752 contra 0,781 do denso. "Híbrido" aqui
  é custo sem retorno.
- **P3 candidato.** q032/q036/q038 sem ouro em nenhum pool: antes de acusar o
  índice, verificar se o rótulo está correto e se o dispositivo está vigente.

---

## 5. Regras de decisão (o que automatizar)

Um `scripts/diagnose.py` lê o relatório de um braço e emite
`{padrão, confiança, etapa, evidência}`:

1. `recall@10 < limiar` e `pool@50 ≥ 0,90` ⇒ **P1-seleção** (top_k/fusão/teto).
2. `recall@10 < limiar` e `pool@50 < 0,90` ⇒ **P1-indexação** (embedding,
   expansão, chunk).
3. `recall@10 ≥ limiar` e `citation_coverage < recall@10 − 0,10` ⇒ **P5**.
4. `citation_coverage ≥ 0,80` e resposta errada ⇒ **P6/P3**; desempata por
   checagem de vigência do ouro e NLI.
5. `groundedness` igual a 1,0 ou 0,0 exatos ⇒ métrica inválida (**P7**),
   não resultado.
6. `p95 >` limiar ⇒ **P12**, mesmo com qualidade alta.

Confiança só é reportada quando o n efetivo do estrato permite: categoria com
n < 10 (ex.: `acao_penal` n=6, `emergencia` n=2) não gera conclusão.

---

## 6. Planejar desde o início: o registro por pergunta

O piloto do PR #11 salva agregados e a lista de `failures`. Isso **descarta a
evidência** que o diagnóstico cruzado precisa: não é possível reconstruir, para
uma pergunta, o que foi recuperado, o que foi citado e o que foi verificado.
Nenhum cruzamento P5/P6/P8 é auditável a posteriori.

Proposta: cada braço grava `data/eval/runs/<run_id>.jsonl`, uma linha por
pergunta:

```json
{
  "run_id": "denso-test40-20261113", "qid": "q024", "categoria": "prazo",
  "dificuldade": "alta", "split": "test", "gold": ["lmp/art16-a"],
  "index": {"collection": "devices_qdrant_dense_current", "points": 4959,
            "corpus_fingerprint": "sha256:...", "embedding": "qwen3-embedding-8b"},
  "prompt_version": "v3", "model": "deepseek-v4.1-flash-1017",
  "expansion": {"rules": ["prazo"], "variants": 4},
  "retrieval": {"pool_dense": 50, "pool_fts": 50, "fused": 50,
                "after_cap": 12, "top_k": 10,
                "gold_ranks": {"lmp/art16-a": 3}},
  "context": {"devices": 12, "tokens": 3400, "truncated": false},
  "generation": {"citations": ["lmp/art16-a"], "claims": 4,
                 "claims_supported": [true, true, false, true],
                 "verification": "accept", "abstained": false},
  "latency_ms": {"expand": 120, "embed": 400, "search": 80, "fuse": 20,
                 "generate": 18500, "verify": 900, "total": 20020},
  "judge": {"answer_correctness": 0.9, "answer_relevance": 0.88,
            "faithfulness_nli": 0.75, "semantic_similarity": 0.83}
}
```

Com esse registro, todo padrão do catálogo vira uma consulta — inclusive os
que hoje exigem rodar o pipeline de novo.

---

## 7. Métricas novas, por custo crescente

1. **Custo zero (offline, a partir de `_pools_150.json`):** P@k, R@k para
   k = 1, 5, 10, 20, 50, MRR/NDCG@5/10/20, "completo@k", posto do primeiro
   ouro, contribuição exclusiva por fonte, teto do pool por pergunta.
2. **Custo zero (metadados):** estratificação por categoria/dificuldade/split,
   IC de Wilson, bootstrap pareado, McNemar.
3. **Um juiz por pergunta:** correção factual contra `resposta_esperada`,
   relevância da resposta, NLI claim × dispositivo citado.
4. **Embedding:** similaridade semântica resposta × `resposta_esperada`
   (reaproveita o encoder já carregado).
5. **Injeção de ruído:** k distratores por pergunta, medir queda de correção —
   é a única forma honesta de medir "noise sensitivity".
6. **Produção:** os mesmos campos em canário, com amostragem e sem juiz em
   tempo real.

---

## 8. Protocolo estatístico mínimo

- n = 35 respondíveis no corte de 40. Erro-padrão de uma proporção em torno de
  0,78 é ~0,07. Diferença de 1 a 3 pontos entre braços é ruído.
- Comparações entre braços usam **bootstrap pareado por pergunta** (mesmas 40
  perguntas), não ICs independentes.
- Decisão de promover exige: IC95 da diferença exclui zero **e** ganho maior
  que 2 erros-padrão pareados.
- `passou`/`falhou` por pergunta é binário: usar McNemar, não média de recall.
- Nenhuma conclusão sobre categoria com n < 10.

---

## 9. Ordem de execução sugerida

| fase | o que entrega | custo |
| --- | --- | --- |
| F0 | funil de atrito e tetos por braço, a partir dos arquivos existentes | horas, sem LLM |
| F1 | `diagnose.py` + registro por pergunta no harness | 1 dia |
| F2 | métricas de juiz (correção, relevância, NLI) nos 4 braços | 1 rodada de 150 |
| F3 | ruído injetado e sensibilidade, só nas 40 do corte | 3 × 40 |
| F4 | canário em produção com o mesmo schema | contínuo |

---

## 10. Armadilhas que invalidam a análise

- Comparar `groundedness` entre braços que medem coisas diferentes (por
  construção vs verificado vs zero).
- Ler `citation_precision` como "a citação tem lastro" — ela mede aderência ao
  gabarito.
- Concluir por categoria com n=2 ou n=3.
- Tratar a LLM pura como "recall zero": ela não recupera por definição; o braço
  serve para medir conhecimento paramétrico e taxa de citação inventada.
- Comparar latência entre execuções concorrentes como se fosse latência de
  produção.
- Otimizar limiar para o split de teste: o número passa a medir o ajuste, não o
  sistema.
