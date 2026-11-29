# Juiz G6 — correção, relevância, lastro e similaridade (e40-live-40)

> **julgamento parcial**: disjuntor/orçamento interromperam a rodada; as perguntas afetadas estão em julgamento.motivos.

## 1. Cabeçalho

| item | valor |
| --- | --- |
| run_id | e40-live-40 |
| gerado_em | 2026-11-29T13:01:24+00:00 |
| modelo do juiz | baidu/ernie-5.5-flash-preview:free |
| rubrica | g6/judge/v1:1be14df4 |
| protocolo | duas_rubricas_isoladas |
| as_of | 2026-11-29 |
| mesmo modelo do gerador | False |
| chamadas lógicas | 75 |
| chamadas HTTP (piso) | 75 |
| linhas lidas / escritas | 40 / 25 |
| sha256 do sidecar (antes) | 9496cbf488772e57ea6c1b1a67ab72ea3656e45fbef2a6b242e7277fa37954db |
| sha256 do sidecar (depois) | 9496cbf488772e57ea6c1b1a67ab72ea3656e45fbef2a6b242e7277fa37954db |
| original intacto | True |
| modelo servido (observado) | baidu/ernie-5.5-flash-preview:free (92) |

Comando: python scripts/judge_run.py --sidecar data/eval/runs/e40-live-40.jsonl --qids q002,q004,q006,q008,q010,q022,q024,q026,q028,q030,q032,q034,q036,q038,q040,q042,q044,q046,q048,q050 --as-of 2026-11-29 --model baidu/ernie-5.5-flash-preview:free --min-interval 10 --max-calls 160 --max-tokens 3000 --max-attempts 3 --retry-sleep 20 --no-zdr --require-calibration --resume --progress --report docs/reviews/etapa4-g6-juiz.md

## 2. Números medidos

**Teto aritmético da correção: 20/20 = 1,000.** 0 das 20 respostas não afirmam nada (abstenção/recusa) e recebem 0 por convenção; o agregado de answer_correctness não pode passar desse teto. O número comparável entre braços é o de com_resposta, não o agregado.

Média de nota não é proporção e não tem IC de Wilson: para a média o relatório mostra média e erro-padrão; o IC95 abaixo é o da proporção p(1,0).

| campo | n | média | erro-padrão | p(1,0) | p(>=0,75) | IC95 | histograma |
| --- | --- | --- | --- | --- | --- | --- | --- |
| answer_correctness | 19 | 0,763 | 0,049 | 6/19 = 0,316 | 15/19 = 0,789 | [0,154; 0,540] | 0.00:0 0.25:1 0.50:3 0.75:9 1.00:6 |
| answer_relevance | 19 | 0,829 | 0,054 | 11/19 = 0,579 | 15/19 = 0,789 | [0,363; 0,769] | 0.00:0 0.25:1 0.50:3 0.75:4 1.00:11 |
| faithfulness_nli | 20 | 0,863 | 0,034 | 10/20 = 0,500 | 19/20 = 0,950 | [0,299; 0,701] | 0.00:0 0.25:0 0.50:1 0.75:9 1.00:10 |
| semantic_similarity | 19 | 0,697 | 0,036 | 1/19 = 0,053 | 15/19 = 0,789 | [0,009; 0,246] | 0.00:0 0.25:1 0.50:3 0.75:14 1.00:1 |

| corte | n | média | p(>=0,75) | IC95 |
| --- | --- | --- | --- | --- |
| com_resposta | 19 | 0,763 | 15/19 = 0,789 | [0,567; 0,915] |
| abstencao | 0 | answer_correctness abstencao: n=0 < 10 (cláusula final de §5) | — | — |

## 3. Por desfecho, categoria e dificuldade

**Por desfecho**

| grupo | n | média | leitura |
| --- | --- | --- | --- |
| desconhecido | 19 | 0,763 | p(>=0,75) = 15/19 = 0,789 |

**Por categoria**

| grupo | n | média | leitura |
| --- | --- | --- | --- |
| acao_penal | 5 | — | categoria acao_penal: n=5 < 10 (cláusula final de §5) |
| medida_protetiva | 7 | — | categoria medida_protetiva: n=7 < 10 (cláusula final de §5) |
| prazo | 5 | — | categoria prazo: n=5 < 10 (cláusula final de §5) |
| servicos | 2 | — | categoria servicos: n=2 < 10 (cláusula final de §5) |

**Por dificuldade**

| grupo | n | média | leitura |
| --- | --- | --- | --- |
| alta | 6 | — | dificuldade alta: n=6 < 10 (cláusula final de §5) |
| baixa | 8 | — | dificuldade baixa: n=8 < 10 (cláusula final de §5) |
| media | 5 | — | dificuldade media: n=5 < 10 (cláusula final de §5) |

## 3.1 Grupos suprimidos (n<10)

A supressão por (grupo, campo) precede toda leitura: abaixo do piso o grupo aparece com n e **sem média**.

| grupo | n | motivo |
| --- | --- | --- |
| answer_correctness / abstencao | 0 | answer_correctness abstencao: n=0 < 10 (cláusula final de §5) |
| answer_relevance / abstencao | 0 | answer_relevance abstencao: n=0 < 10 (cláusula final de §5) |
| faithfulness_nli / abstencao | 0 | faithfulness_nli abstencao: n=0 < 10 (cláusula final de §5) |
| semantic_similarity / abstencao | 0 | semantic_similarity abstencao: n=0 < 10 (cláusula final de §5) |
| categoria acao_penal | 5 | categoria acao_penal: n=5 < 10 (cláusula final de §5) |
| categoria medida_protetiva | 7 | categoria medida_protetiva: n=7 < 10 (cláusula final de §5) |
| categoria prazo | 5 | categoria prazo: n=5 < 10 (cláusula final de §5) |
| categoria servicos | 2 | categoria servicos: n=2 < 10 (cláusula final de §5) |
| dificuldade alta | 6 | dificuldade alta: n=6 < 10 (cláusula final de §5) |
| dificuldade baixa | 8 | dificuldade baixa: n=8 < 10 (cláusula final de §5) |
| dificuldade media | 5 | dificuldade media: n=5 < 10 (cláusula final de §5) |

## 4. Concordância (piso de ruído)

Amostra de 10 qids (semente 20261126): q004, q006, q008, q022, q030, q032, q034, q038, q040, q042

| campo | n | % acordo | MAD | κ (kappa quadrática) | maior salto | leitura |
| --- | --- | --- | --- | --- | --- | --- |
| answer_correctness | 9 | 0,778 | 0,056 | 0,877 | 0,250 | estável |
| answer_relevance | 9 | 0,778 | 0,056 | 0,900 | 0,250 | estável |
| faithfulness_nli | 10 | 0,800 | 0,050 | 0,583 | 0,250 | ruído alto: nenhuma comparação entre grupos é conclusiva |
| semantic_similarity | 9 | 0,667 | 0,083 | 0,690 | 0,250 | moderado |

## 5. Calibração (4 casos-âncora)

ok = True (chamadas: 5); os extremos têm tolerância zero de propósito: é o que separa leniência de ruído.

| caso | rubrica | campo | esperado | obtido | tolerância | ok |
| --- | --- | --- | --- | --- | --- | --- |
| cal-01 | correcao | answer_correctness | 1,00 | 1,00 | 0,00 | True |
| cal-01 | correcao | answer_relevance | 1,00 | 1,00 | 0,00 | True |
| cal-01 | correcao | semantic_similarity | 1,00 | 1,00 | 0,00 | True |
| cal-02 | correcao | answer_correctness | 0,00 | 0,00 | 0,00 | True |
| cal-02 | correcao | answer_relevance | 1,00 | 1,00 | 0,25 | True |
| cal-02 | correcao | semantic_similarity | 0,25 | 0,00 | 0,25 | True |
| cal-03 | correcao | answer_correctness | 0,00 | 0,00 | 0,25 | True |
| cal-03 | correcao | answer_relevance | 0,00 | 0,00 | 0,25 | True |
| cal-03 | correcao | semantic_similarity | 0,00 | 0,00 | 0,25 | True |
| cal-04 | correcao | answer_correctness | 0,50 | 0,50 | 0,25 | True |
| cal-04 | lastro | faithfulness_nli | 0,50 | 0,50 | 0,25 | True |

## 6. Matrizes P6/P3 e P7

P6/P3 — correção alta (answer_correctness >= 0,75) x cobertura alta (gold_citation_share >= 0,80):

| célula | n | conclusivo |
| --- | --- | --- |
| correcao_alta_e_cobertura_alta | 6 | False |
| correcao_alta_e_cobertura_baixa | 9 | False |
| correcao_baixa_e_cobertura_alta | 2 | False |
| correcao_baixa_e_cobertura_baixa | 2 | False |

Célula com n<10 não conclui; a cobertura deste run não decide P6/P3 sozinha (a regra exige cobertura >= 0,80 e o run mediu menos).

P7 — verificador (groundedness == 1,0) x juiz (faithfulness_nli == 1,0): n = 20, Cohen κ = 0,000.

| célula | n | conclusivo |
| --- | --- | --- |
| ambos_aprovam | 10 | True |
| so_verificador | 10 | True |
| so_juiz | 0 | False |
| nenhum | 0 | False |

O verificador é degenerado neste run (1,0 nas respostas e 0,0 nas abstenções); o contraste não valida o juiz.

## 7. O que não foi medido

| campo | efeito | como medir |
| --- | --- | --- |
| faithfulness_nli (juiz) | N1: não é NLI; é a opinião do juiz sobre o contexto entregue, sem entailment model nem rótulo por claim | NLI multilíngue (ex. DeBERTa-MNLI) ou API de entailment, por claim |
| semantic_similarity (juiz) | N2: não é cosseno; não há encoder offline nesta máquina | OpenRouterEncoder (rede) ou sentence-transformers (extra ml) |
| independência do juiz | N3: o mesmo modelo gratuito do gerador julga; auto-preferência não medida | --model de outra família + kappa entre juízes |
| avaliação cega | N4: o juiz vê a resposta_esperada (é o pedido do item); ancoragem não medida | juiz cego por rubrica sem referência + anotação humana |
| acurácia do juiz contra humano | N5: os 4 casos-âncora são calibração interna, não validação humana | 30 respostas anotadas por duas pessoas e kappa humano x juiz |
| o direito objetivo | N6: a referência é uma redação (campo fonte da pergunta), não o direito | revisão jurídica por especialista |
| produção | N8: julga o replay de 09/11, 40 perguntas, um modelo gratuito | canário com o mesmo schema em tráfego real |
| custo em USD | N9: o modelo free não devolve preço; só chamadas lógicas e latência | contabilidade do provedor |
| deriva do modelo free | N10: a medição é de uma janela | repetir a amostra em outra semana e comparar kappa |

## 8. Reprodução

| arquivo | conteúdo |
| --- | --- |
| C:\Users\tito\OneDrive\Documentos\Projetos\RES-IA-challenge-2\data\eval\runs\e40-live-40.judged.jsonl | registros v1 com judge e trace.judge; o original nunca é escrito |
| C:\Users\tito\OneDrive\Documentos\Projetos\RES-IA-challenge-2\data\eval\runs\e40-live-40.judge-calls.jsonl | 1 linha por chamada lógica, append-only, raw truncado em 4000 caracteres |
| C:\Users\tito\OneDrive\Documentos\Projetos\RES-IA-challenge-2\data\eval\runs\e40-live-40.judge.meta.json | configuração, coorte, calibração, P13, agregados, concordância, integridade |
| C:\Users\tito\OneDrive\Documentos\Projetos\RES-IA-challenge-2\data\eval\runs\e40-live-40.judge.calibracao.json | painel de calibração |

Comando exato da rodada:

    python scripts/judge_run.py --sidecar data/eval/runs/e40-live-40.jsonl --qids q002,q004,q006,q008,q010,q022,q024,q026,q028,q030,q032,q034,q036,q038,q040,q042,q044,q046,q048,q050 --as-of 2026-11-29 --model baidu/ernie-5.5-flash-preview:free --min-interval 10 --max-calls 160 --max-tokens 3000 --max-attempts 3 --retry-sleep 20 --no-zdr --require-calibration --resume --progress --report docs/reviews/etapa4-g6-juiz.md

## 9. Ressalvas (as sete obrigatórias)

1. **Juiz não é NLI nem cosseno**: faithfulness_nli e semantic_similarity são opinião de um LLM; não são entailment nem similaridade por embedding (cosseno) e não são comparáveis a limiares de NLI/embedding da literatura.
2. **Mesmo modelo do gerador**: o modelo do juiz é o mesmo que gerou as respostas (baidu/ernie-5.5-flash-preview:free); auto-preferência não medida. O meta grava juiz.mesmo_modelo_do_gerador e --model é o caminho de saída.
3. **Temperatura 0 é pedida, não garantida**: o corpo da requisição leva temperature 0, mas o provedor gratuito pode ignorar; a concordância medida é o que quantifica o ruído.
4. **O juiz vê a resposta_esperada**: não é avaliação cega, e a resposta_esperada é uma redação de referência (campo fonte da pergunta), não o direito objetivo.
5. **Abstenção conta 0**: 5 das 35 respostas não afirmam nada, o que fixa o teto aritmético da média em 30/35 = 0,857; o número comparável entre braços é o das respostas com_resposta.
6. **n<10 é suprimido**: por categoria só medida_protetiva sustenta leitura neste corte; os demais grupos aparecem com n e sem média na seção de suprimidos.
7. **É o replay de 09/11, não produção**: 40 perguntas, uma recuperação congelada e um modelo gratuito; nada aqui generaliza para tráfego real.

