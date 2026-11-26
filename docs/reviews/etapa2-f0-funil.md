# Etapa 2 · F0 offline: funil de atrito e sweep de configuração (E2.1)

**Escopo.** Offline puro: lê o pool e as perguntas, reproduz fusão, teto por artigo, ordem de etapas e profundidade com o código de produção. Nenhum Postgres, Qdrant, encoder ou LLM foi aberto; nada de geração, citação, latência ou juiz semântico entra neste relatório.

**Artefato bruto.** data/eval/_offline_sweep.json — derivado e **não versionado** (.gitignore:47); o relatório inteiro é gerado a partir dele. Commit b9b5b8bad0a02e9b4050255a1031292da53eaa7d · semente 20261126 · bootstrap 10000.

**Entradas.** pool b5bdefd884ec… (569337 bytes, mtime 2026-11-09T12:53:39+00:00); perguntas b5d8facb246e… (64568 bytes).

> **Mundo de 43 (pré-1.3b).** O pool foi gerado antes da regra de expansão do item 1.3b: das 110 perguntas, 43 tinham expansão na geração. q032, q036 e q038 têm expanded sem expansão efetiva (q038 difere só pelo ruído de retrieval). **Nenhum ganho medido aqui pode ser atribuído ao item 1.3b.**

> **Duas coortes, nunca misturadas.** cut_test40 (35 respondíveis de 40 linhas do split test) é a coorte de decisão; answerable110 é replicação descritiva e inclui dev. Toda linha de sweep, comparação, McNemar e funil carrega cohort. Nenhuma conclusão por categoria sai daqui (a maior categoria do corte tem n=17, mas §8 exige n>=10 por categoria e este item não estratifica).


## 1. Coortes

| coorte | linhas | respondíveis | papel |
| --- | --- | --- | --- |
| cut_test40 | 40 | 35 | decisão primária |
| answerable110 | 110 | 110 | replicação descritiva |

## 2. Funil de atrito

| etapa | métrica | valor | perda atribuível (rótulo) |
| --- | --- | --- | --- |
| pool denso expandido, sem teto (50) | R@50 | 0,9000 | loss_pool = 0,1000 (1 − R@50 do pool) |
| idem | R@20 | 0,8857 | — |
| idem | R@10 | 0,8476 | perda do pool no top-10 = 0,1524 (1 − R@10 do pool; não é loss_selection) |
| idem | completo@10 | 0,7714 | — |
| referência (w0.2, d10, teto 3, produção) | R@10 | 0,7905 | loss_selection = 0,1095 (R@50 do pool − R@10 da referência) |
| idem | completo@10 | 0,6571 | loss_completeness = 0,1333 (R@10 da referência − completo@10 da referência) |

Cada perda parte da etapa imediatamente anterior: loss_pool = 1 − R@50 (pool); loss_selection = R@50 (pool) − R@10 (referência); loss_completeness = R@10 (referência) − completo@10 (referência). O valor 1 − R@10 do pool = 0,1524 não é loss_selection: ele mede a queda de 50 para 10 dentro do pool, sem passar pela referência; a perda de geração é n/d.


A perda de geração não é medida: citation_coverage é null com motivo (citation_coverage exige geração e citação (LLM); não medido offline). O funil fecha as quatro linhas de §3 do diagnóstico na coorte de decisão; a replicação descritiva está no JSON (R@50 0,9045).


## 3. Tetos aritméticos

O gabarito tem |ouro| 1, 2 ou 3; nenhum limiar acima do teto pode ser atingido. Na coorte de decisão, P@5 tem média 0,3600 e máximo 0,6000; nas 110, média 0,3800 e máximo 0,6000.

| limiar publicado | coorte | teto máximo | alcançável? | motivo |
| --- | --- | --- | --- | --- |
| precision@5 >= 0,7000 | cut_test40 | 0,6000 | não | impossível: limiar 0.7000 > teto máximo 0.6000 de precision@5; §2 (teto aritmético do gabarito: |ouro| <= 3) |
| precision@5 >= 0,7500 | cut_test40 | 0,6000 | não | impossível: limiar 0.7500 > teto máximo 0.6000 de precision@5; §2 (teto aritmético do gabarito: |ouro| <= 3) |
| citation_precision >= 0,9500 | cut_test40 | n/d | não | não medido offline (exige geração); o oráculo publicado mede 0,900 < 0,95 (docs/reviews/auditoria-rag-2026-11.md:158-162) |
| precision@5 >= 0,7000 | answerable110 | 0,6000 | não | impossível: limiar 0.7000 > teto máximo 0.6000 de precision@5; §2 (teto aritmético do gabarito: |ouro| <= 3) |
| precision@5 >= 0,7500 | answerable110 | 0,6000 | não | impossível: limiar 0.7500 > teto máximo 0.6000 de precision@5; §2 (teto aritmético do gabarito: |ouro| <= 3) |
| citation_precision >= 0,9500 | answerable110 | n/d | não | não medido offline (exige geração); o oráculo publicado mede 0,900 < 0,95 (docs/reviews/auditoria-rag-2026-11.md:158-162) |

citation_precision >= 0,95 não é medido offline; o oráculo publicado fica abaixo de 0,95, então o limiar reprova até o teto de geração — não é evidência sobre o retrieval.


## 4. Sweep

Grade principal: 5 pesos × 3 profundidades × 3 tetos = 45 configurações, × 2 ordens × 2 variantes = 180 medições, todas na coorte de decisão. A referência é a configuração de produção (w0.2, d10, teto 3, ordem produção, variante expanded). Nenhum número abaixo de ~2 perguntas-unidades é lido como efeito: o piso de ruído reportado pelo diagnóstico é de 0,5–1,0 pergunta-unidade.

| config | w | d | teto | ordem | variante | R@10 | completo@10 | realized médio |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| w0_d10_c3_back_exp | 0,0000 | 10 | 3 | backfill | expanded | 0,8190 | 0,7143 | 10,0000 |
| w0_d10_c3_prod_exp | 0,0000 | 10 | 3 | production | expanded | 0,8190 | 0,7143 | 9,3714 |
| w0_d20_c3_back_exp | 0,0000 | 20 | 3 | backfill | expanded | 0,8190 | 0,7143 | 20,0000 |
| w0_d20_c3_prod_exp | 0,0000 | 20 | 3 | production | expanded | 0,8190 | 0,7143 | 18,5143 |
| w0_d30_c3_back_exp | 0,0000 | 30 | 3 | backfill | expanded | 0,8190 | 0,7143 | 30,0000 |
| w0_d30_c3_prod_exp | 0,0000 | 30 | 3 | production | expanded | 0,8190 | 0,7143 | 27,4286 |
| w0.05_d10_c3_back_exp | 0,0500 | 10 | 3 | backfill | expanded | 0,8048 | 0,6857 | 10,0000 |
| w0.05_d10_c3_prod_exp | 0,0500 | 10 | 3 | production | expanded | 0,8048 | 0,6857 | 9,4000 |
| w0.05_d20_c3_back_exp | 0,0500 | 20 | 3 | backfill | expanded | 0,8048 | 0,6857 | 20,0000 |
| w0.05_d20_c3_prod_exp | 0,0500 | 20 | 3 | production | expanded | 0,8048 | 0,6857 | 18,5429 |

Efeito da ordem de etapas (mesma config, teto 3, w0.2):

| ordem | d | R@10 | completo@10 | realized médio |
| --- | --- | --- | --- | --- |
| production | 10 | 0,7905 | 0,6571 | 9,6286 |
| backfill | 10 | 0,7905 | 0,6571 | 10,0000 |
| production | 20 | 0,7905 | 0,6571 | 18,4857 |
| backfill | 20 | 0,7905 | 0,6571 | 20,0000 |
| production | 30 | 0,7905 | 0,6571 | 27,4286 |
| backfill | 30 | 0,7905 | 0,6571 | 30,0000 |

A ordem produção trunca antes do teto e entrega menos que o pedido; a ordem backfill reabastece e sempre entrega depth. Como R@10 é idêntico nas duas, qualquer leitura de ganho de profundidade precisa separar alcance de reordenação. A lista curta pelo teto não vira nulo: é comportamento real e aparece em realized. A regra pool_short é coberta pelo teste T3 e **não foi exercitada neste artefato**: o menor pool fundido tem 71 candidatos, acima da maior profundidade (30), e nenhuma linha do sweep é nula por pool curto.


## 5. Exclusividade: 31 × 24

Regra declarada: unidade **dispositivo-ouro por pergunta** (gold_cell_device), dedupe **device_id_por_pergunta**, identidade de ouro = device_id; a fonte é a variante (raw ou expanded) e a coorte é a chave da tabela. **Não há escolha de regra para chegar em 31**: as duas regras produzem números diferentes porque a variante muda os pools. O **31 é o número publicado pela auditoria** (§3-A3, linha 127); o **24 é a reconciliação do plano §2.5 sob a variante expanded**, que é a canônica da produção. raw reproduz os 31; expanded dá 24.

| coorte | variante | denso exclusivo | FTS exclusivo | ouro ausente | sem nenhum ouro |
| --- | --- | --- | --- | --- | --- |
| cut_test40 | expanded | 24 | 0 | 4 | q032, q036, q038 |
| cut_test40 | raw | 31 | 0 | 7 | q002, q032, q036, q038 |
| answerable110 | expanded | 74 | 1 | 16 | q032, q036, q038, q039 |
| answerable110 | raw | 108 | 3 | 28 | q002, q031, q032, q033, q035, q036, q037, q038, q039 |

No corte, o P15 se sustenta: FTS exclusivo = 0 nas duas variantes. Nas 110/expanded o FTS acha 1 ouro exclusivo (q113), o que não contradiz o P15 do corte — mas muda o alcance da frase se as coortes forem misturadas.


## 6. Estatística

Protocolo de §8: bootstrap **pareado por pergunta** (unidade = pergunta; vetor de diferenças), semente 20261126, B=10000, IC95 percentil; McNemar **exato** bicaudal sobre passou/falhou (completo@10). **Os ICs não são corrigidos para multiplicidade**: 45 configurações × 2 ordens × 2 variantes contra a referência, ~2 falsos positivos esperados a alpha=0,05; nenhuma promoção se sustenta em um par isolado. promover exige IC95 excluindo zero **e** Δ > 2·EP pareado.

| id | coorte | métrica | n | média A | média B | Δ | IC95 | EP | 2·EP | decisão |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| R3_w0_vs_ref | cut_test40 | recall@10 | 35 | 0,8190 | 0,7905 | 0,0286 | [0,0000, 0,0714] | 0,0199 | 0,0398 | inconclusivo |
| R3_complete10 | cut_test40 | complete@10 | 35 | 0,7143 | 0,6571 | 0,0571 | [0,0000, 0,1429] | 0,0398 | 0,0796 | inconclusivo |
| R2_d20_vs_ref | cut_test40 | recall@10 | 35 | 0,7905 | 0,7905 | 0,0000 | [0,0000, 0,0000] | 0,0000 | 0,0000 | inconclusivo |
| R2_d30_vs_ref | cut_test40 | recall@10 | 35 | 0,7905 | 0,7905 | 0,0000 | [0,0000, 0,0000] | 0,0000 | 0,0000 | inconclusivo |
| R2_d20_complete10 | cut_test40 | complete@10 | 35 | 0,6571 | 0,6571 | 0,0000 | [0,0000, 0,0000] | 0,0000 | 0,0000 | inconclusivo |
| ORDEM_backfill_vs_producao | cut_test40 | recall@10 | 35 | 0,7905 | 0,7905 | 0,0000 | [0,0000, 0,0000] | 0,0000 | 0,0000 | inconclusivo |
| R3_w0_vs_ref_110 | answerable110 | recall@10 | 110 | 0,7621 | 0,7621 | 0,0000 | [-0,0273, 0,0273] | 0,0129 | 0,0258 | inconclusivo |
| R3_complete10_110 | answerable110 | complete@10 | 110 | 0,6545 | 0,6364 | 0,0182 | [-0,0273, 0,0636] | 0,0223 | 0,0446 | inconclusivo |
| R2_d20_vs_ref_110 | answerable110 | recall@10 | 110 | 0,7621 | 0,7621 | 0,0000 | [0,0000, 0,0000] | 0,0000 | 0,0000 | inconclusivo |
| R2_d30_vs_ref_110 | answerable110 | recall@10 | 110 | 0,7621 | 0,7621 | 0,0000 | [0,0000, 0,0000] | 0,0000 | 0,0000 | inconclusivo |

Δ é a média pareada por pergunta; delta_question_units = Δ × n (em recall, perguntas-unidades; em complete@k, perguntas equivalentes); delta_gold_devices = soma dos dispositivos-ouro ganhos no top-k (não é Δ × n). gold_devices_lost conta o lado oposto.


McNemar exato (b = A passa e B falha; c = A falha e B passa):

| id | coorte | b | c | p exato | decisão |
| --- | --- | --- | --- | --- | --- |
| R3_complete10 | cut_test40 | 2 | 0 | 0,50000 | sem_evidencia |
| R2_d20_complete10 | cut_test40 | 0 | 0 | 1,00000 | sem_discordancia |
| R2_d30_complete10 | cut_test40 | 0 | 0 | 1,00000 | sem_discordancia |
| R3_complete10_110 | answerable110 | 4 | 2 | 0,68750 | sem_evidencia |

### R3 — desligar o braço lexical (peso 0)

R@10(w=0) = **0,8190** contra R@10(w=0,2) = **0,7905**; Δ = **0,0286**, IC95 [0,0000, 0,0714], EP pareado 0,0199, 2·EP 0,0398. O Δ equivale a 1,0 pergunta-unidade do corte e a 2 dispositivos-ouro ganhos no top-10 (q006 e q076 têm |ouro|=2 cada e ganham 1 dispositivo cada; perdidos: 0). Perguntas em que w=0 melhora: q006, q076. q074 **não** reproduz como perda (tem os dois ouros no top-10 nas duas configurações). complete@10: b=2, c=0, p exato = 0,50000 (sem_evidencia).


Na replicação das 110, Δ = 0,0000 (IC95 [-0,0273, 0,0273], 0,0 pergunta-unidade).


**Veredito R3: inconclusivo.** O ponto estimado é favorável, mas o IC95 inclui zero e o ganho fica abaixo de 2·EP; no protocolo §8 isso não promove. O P15 (FTS sem ouro exclusivo no corte) se sustenta, mas ele não sustenta sozinho a promoção: a evidência é de 1,0 pergunta-unidade (2 dispositivos-ouro ganhos), dentro do piso de ruído (0,5–1,0), e a auditoria superestima ao listar q074. Medido offline, sobre o snapshot de 2026-11-25, mundo de 43, sem geração.


### R2 — subir a profundidade (e o reranker, não medido)

Com a referência fixa (w0.2, teto 3, produção), R@10 é **0,7905** em d=20 contra **0,7905** em d=10: Δ = 0,0000, IC95 [0,0000, 0,0000]. Em d=30 o Δ é 0,0000. O que muda com a profundidade é o alcance, não o top-10: completo@20 em d=20 é 0,8286 contra completo@10 em d=10 0,6571; são k diferentes, então isso não é ganho de R@10.


A ordem de produção trunca antes do teto: no corte, d=10 entrega 9 perguntas com lista curta (13 slots faltando), d=20 entrega 18 (53) e d=30 entrega 24 (90); nas 110, d=30 entrega 71 perguntas curtas (270 slots). O reranker 'só sobre o par irmão' não é medido: o pool é uma consulta por variante, sem subperguntas instrumentadas.


**Veredito R2: inconclusivo.** Subir a profundidade, sozinho e na ordem de produção, não muda R@10 nem complete@10; ganha alcance em k maior, mas isso é consequência de pedir mais postos e é limitado pelo teto (lista curta em 64,5% das perguntas em d=30). A parte do reranker não é medida neste ambiente. Medido offline, sobre o snapshot de 2026-11-25, mundo de 43, sem geração.


### Sensibilidade a lista curta

| recorte | coorte | n | Δ | IC95 | decisão |
| --- | --- | --- | --- | --- | --- |
| R3_w0_vs_ref_realized10 | cut_test40 | 22 | 0,0455 | [0,0000, 0,1136] | inconclusivo |
| R2_d20_vs_ref_realized_full | cut_test40 | 17 | 0,0000 | [0,0000, 0,0000] | inconclusivo |

O recorte acima restringe a comparação às perguntas em que as duas configurações entregam a lista cheia; ele existe para mostrar que o resultado não é artefato de lista curta — não substitui a medição primária.


## 7. Reconciliação de números publicados

| afirmação | fonte | medido | veredito |
| --- | --- | --- | --- |
| 31 dispositivos-ouro densos exclusivos no corte (raw) | docs/reviews/auditoria-rag-2026-11.md:127 | 31 | reproduzido |
| 24 dispositivos-ouro densos exclusivos no corte (expanded) | .diag/etapa2/E2.1/plan.md §2.5 (reconciliação da variante expanded) | 24 | reproduzido |
| FTS sem dispositivo-ouro exclusivo no corte | docs/reviews/auditoria-rag-2026-11.md:126-127 | raw=0; expanded=0 | reproduzido |
| três perguntas falham só no híbrido: q006, q074, q076 | docs/reviews/auditoria-rag-2026-11.md:128 | q006, q076 | parcialmente_reproduzido |
| R3 (peso lexical 0) rende +3 p.p. de R@10 no corte | docs/reviews/auditoria-rag-2026-11.md:193 | 0,0286 | reproduzido_aproximado |
| R2 (profundidade 20–30) rende +4 perguntas no corte | docs/reviews/auditoria-rag-2026-11.md:192 | r10_fixed_delta=0,0000; reach_complete_delta_questions=6,0000 | nao_reproduzido_offline |
| R@10 do braço híbrido publicado (0,7524) contra o pipeline offline | data/eval/arms_hibrido.json (rag_hibrido) | 0,0381 | nao_reproduzivel |
| R@10 do braço denso publicado (0,7810) contra o denso offline com teto 3 | data/eval/arms_denso.json (rag_denso) | 0,0381 | nao_reproduzivel |
| q074 não perde ouro ao desligar o peso lexical | docs/reviews/auditoria-rag-2026-11.md:128 | sim | reproduzido |

Os braços publicados não são reproduzíveis dentro de ~1,3 pergunta-unidade: o pool vivo da rodada não é o snapshot (ver a tabela acima). Por isso a linha de base do sweep é a configuração offline, nunca o número do braço publicado.


## 8. Não medido

Nada abaixo vira 0, 0.0 ou estimativa. No JSON é null + motivo; aqui é 'NÃO MEDIDO, nunca estimado'.

| item | por quê | o que exigiria |
| --- | --- | --- |
| citation_coverage, citation_precision | requer geração e citação (LLM) | rodada de 150 com o pipeline completo |
| groundedness, abstenção, roteamento de emergência, juiz semântico | idem (LLM + verificação) | F2/F3 de §9 do plano de diagnóstico |
| latência p50/p95 | exige stack e carga | G5, com concorrência real |
| efeito do reranker e do split de subperguntas | o pool é uma consulta por variante, sem plan.subperguntas | instrumentar trace.retrieval.pool (DEP-2) e rodar com o encoder |
| proveniência do índice do snapshot | o artefato não registra collection, points nem fingerprint do corpus | recapturar os pools com metadados |
| vigência por data_fato | o pool não foi filtrado por data (9 das 110 perguntas têm data_fato) | busca com filtro temporal no Qdrant/Postgres |
| efeito do item 1.3b | o pool é anterior à regra de expansão atual; mundo de 43 | regenerar os pools com a regra atual |
| rótulo de q032/q036/q038/q039 | exige auditoria de dados | R6 |
| diferença real entre braços publicados e o snapshot | o pool da rodada não foi preservado | reapanhar os pools junto dos relatórios |

## 9. Reprodutibilidade

    .venv\Scripts\python.exe scripts\offline_sweep.py ^
      --pools data\eval\_pools_150.json ^
      --questions data\eval\questions_150.jsonl ^
      --out data\eval\_offline_sweep.json ^
      --tables-out .agwork\E2.1\tables.md ^
      --report-out docs\reviews\etapa2-f0-funil.md

Duas execuções sobre as mesmas entradas produzem JSON byte a byte idêntico (generated_at é o mtime do pool, não o relógio). Sem o pool, o CLI sai com 2, cita .gitignore:47 e o gerador, e não escreve saída parcial; os testes que dependem do artefato viram skip nominal.

Todo número deste relatório é folha de _offline_sweep.json; os caminhos abaixo reconferem os principais sem recalcular nada:

| número | caminho no JSON |
| --- | --- |
| R@10/@20/@50 e completo@10 do pool | funnel.cut_test40.pool.metrics.{recall.10, recall.20, recall.50, complete.10} |
| R@10 e completo@10 da referência | funnel.cut_test40.reference.metrics.{recall.10, complete.10} |
| exclusividade 31 (raw) e 24 (expanded) | exclusivity.cut_test40.{raw,expanded}.dense_only |
| Δ, IC95, EP e decisão de R3 | comparisons[id=R3_w0_vs_ref] |
| Δ, IC95, EP e decisão de R2 | comparisons[id=R2_d20_vs_ref] e comparisons[id=R2_d30_vs_ref] |
| McNemar de R3 | mcnemar[id=R3_complete10] |
| tetos por tamanho de ouro | ceilings.answerable110.{precision,recall,complete} |
| as 180 medições | sweep[].{config_id, depth, cap, order, variant, metrics, realized} |

## 10. Ressalvas

- **Mundo de 43 (pré-1.3b).** O pool é anterior à regra de expansão; q032/q036/q038 não foram expandidas. Nenhum ganho aqui é atribuído ao 1.3b.
- **Braços publicados não reproduzíveis.** Rodaram com pool vivo e split de subperguntas; o snapshot não os contém.
- **Ordem truncar→teto.** A produção trunca antes do teto e nunca reabastece; o sweep mede as duas ordens separadamente.
- **Lista curta pelo teto.** Em d=30 a produção entrega menos que 30 em 2 de cada 3 perguntas; realized e a sensibilidade por lista cheia estão no JSON.
- **Coortes.** 110 inclui dev; a decisão é no corte, e a replicação das 110 é descritiva. Nenhuma conclusão por categoria.
- **Multiplicidade.** ICs não corrigidos; ~2 falsos positivos esperados na grade. Promoção exige replicação no split dev.
- **Geração.** citation_coverage, groundedness, abstenção, latência e juiz semântico não são medidos aqui.


**Resumo em uma linha.** Funil de §3 reproduzido no corte; R3 e R2 ficam **inconclusivo** offline — nenhum dos dois cruza o critério de promoção de §8, e a parte de reranker de R2 não é mensurável neste ambiente.

