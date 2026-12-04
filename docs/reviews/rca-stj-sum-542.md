# RCA — `stj-sum-542`: vocabulário de consulta, não indexação

**Item** 1.3 · **Data** 2026-11-25 · **HEAD** `cf8e174` · **Autoria** item 1.3 (RCA)
**Escopo** diagnóstico offline. Nenhum arquivo de `src/` foi alterado e nenhuma reindexação
foi executada. A correção proposta é dependência declarada (§10), não deste item.

Complementa [auditoria-rag-2026-11.md](auditoria-rag-2026-11.md) — defeito 1 de §4 (linhas
171–173, antes da nota de correção), §3-A2 (linhas 116–118), R1 e R6 de §5 — e
[diagnostico-cruzado-plano.md](diagnostico-cruzado-plano.md) §6 (registro por pergunta).
Harness de reprodutibilidade: [tests/unit/test_sumula_542_rca.py](../../tests/unit/test_sumula_542_rca.py).

**Como ler os números.** Todo número abaixo sai de um comando **nesta página**, rodado na raiz
do repositório com `.venv\Scripts\python.exe` (PowerShell 7) — no host que tem os dois
artefatos derivados e **não versionados**: `data/eval/_pools_150.json` (`.gitignore:47`, os
ranks) e `data/processed/*.jsonl` (`.gitignore:24`, a mediana e o percentil de §5). O que
deixa de ser reconferível sem eles está declarado em §9. "Rank" é a posição 1-based na lista do
pool; `>50` significa **ausente** do pool, que guarda 50 itens por variante e por fonte — o
posto exato acima disso não é recuperável offline. Não há estimativa, intervalo nem projeção de
recall neste documento.

**A fonte dos ranks não é versionada.** `data/eval/_pools_150.json` está em `.gitignore:47`
(`data/eval/_*`). O documento não pede confiança: o teste 7
(`test_pools_batem_com_o_sweep`) recalcula R@10 e R@50 a partir do arquivo e exige que fechem
com `sweep_retrieval.json` e com a auditoria §2.2. É o **único** teste que valida a fonte. Sem
o artefato, ele e o teste 2 viram `skip` nominal, e os ranks deste doc deixam de ser
reconferíveis (§9).

O harness inteiro **neste host** (com os dois artefatos):

```powershell
.venv\Scripts\python.exe -m pytest tests/unit/test_sumula_542_rca.py -q -p no:cacheprovider
```

Saída: `7 passed`.

O mesmo harness em **clone limpo** — árvore do `HEAD` por `git archive`, sem
`_pools_150.json` e sem `data/processed`; o `Copy-Item` garante que roda a versão da árvore
mesmo quando o arquivo de teste ainda não está no commit (depois do item 1.3b ele é redundante,
mas inofensivo):

```powershell
$repo = (Get-Location).Path
$clone = Join-Path $env:TEMP "rca542-cleanclone"
$tar = Join-Path $env:TEMP "rca542-cleanclone.tar"
if (Test-Path $clone) { Remove-Item -Recurse -Force $clone }
New-Item -ItemType Directory -Path $clone | Out-Null
git archive --format=tar --output=$tar HEAD
tar -xf $tar -C $clone
Copy-Item "$repo/tests/unit/test_sumula_542_rca.py" "$clone/tests/unit/" -Force
Push-Location $clone
& "$repo\.venv\Scripts\python.exe" -m pytest tests/unit/test_sumula_542_rca.py -q -p no:cacheprovider -rs
echo ('pytest exit: ' + $LASTEXITCODE)
Pop-Location
Remove-Item -Recurse -Force $clone
Remove-Item -Force $tar
```

Saída: `5 passed, 2 skipped` e `pytest exit: 0`. Os dois skips são os testes 2 e 7, os únicos
que dependem de `_pools_150.json`. O teste 3 **não** faz skip: sem `data/processed` ele usa a
constante de §5 como âncora declarada (§9).

## 1. Resumo

**Não é indexação: é vocabulário de consulta fora da regra de expansão.**

- **11** perguntas do dataset têm `stj-sum-542` como único dispositivo-ouro; **7** aparecem em
  algum pool (todas com posto ≤ 6) e **4 nunca aparecem**: q032, q036, q038, q039.
- **5** das 7 só aparecem porque a expansão disparou — q002, q031, q033, q035, q037; as outras
  duas (q034, q040) já estavam no pool cru.
- **5 perguntas chegam ao rank 1, em 7 células**: q034 (denso expandido); q035 e q037 (denso e
  FTS expandido); q002 e q031 (FTS expandido).
- as 4 invisíveis dizem *representar*, *queixa*, *autorizar* e *boletim*; a regra
  determinística só dispara com `denunci*` (`src/retrieve/query.py:177-182`).

| teste do harness | o que trava |
| --- | --- |
| `test_542_existe_na_semente_e_esta_vigente` | H1(a): existe, vigente, com `qdrant_point_id` (§4) |
| `test_542_aparece_em_pool_e_no_rank_1` | H1(c): 7/11 no pool, rank 1 (§3) |
| `test_contexto_do_542_nao_domina` | H2: `share` 0,2692 < mediana 0,3721 (§5) |
| `test_expansao_so_dispara_com_denuncia` | H3 na RCA: 6 expandem, 5 não (§6); desde o item 1.3b, **registro do estado implementado**: 9 expandem, 2 não (§10) |
| `test_sobreposicao_lexical_do_542` | H3: 9 sem termo em comum (§6) |
| `test_recall_acao_penal_do_corte` | 6 perguntas, 4 falhas, 2/6 = 0,3333 (§3) |
| `test_pools_batem_com_o_sweep` | valida o artefato contra o sweep e ancora o 0,905 (§3) |

```powershell
.venv\Scripts\python.exe -c "import json;d=json.load(open('data/eval/_pools_150.json',encoding='utf-8'));Q=['q002','q031','q032','q033','q034','q035','q036','q037','q038','q039','q040'];f=lambda q,v,l:(lambda L:L[0] if L else None)([i for i,(x,_) in enumerate(d[q][v][l],1) if x=='stj-sum-542']);[print(q,f(q,'raw','dense'),f(q,'expanded','dense'),f(q,'raw','fts'),f(q,'expanded','fts')) for q in Q];P=lambda q:any(f(q,v,l) for v in ('raw','expanded') for l in ('dense','fts'));print('em_pool',sum(map(P,Q)));print('nunca',[q for q in Q if not P(q)])"
```

Saída: as 11 linhas da tabela de §3 (rank denso cru / denso expandido / FTS cru / FTS expandido,
`None` = ausente), depois `em_pool 7` e `nunca ['q032', 'q036', 'q038', 'q039']`.

## 2. O que a auditoria afirmou × o que os dados mostram

| afirmação da auditoria | status | evidência medida |
| --- | --- | --- |
| "`stj-sum-542` **não aparece em nenhum pool** (q032, q036, q038)" (§3-A2) | **verdadeira para os 3 qids citados** | os três não aparecem em nenhuma das 4 listas (denso/FTS, cru/expandido); o escopo, porém, é de 3 perguntas, não do dispositivo |
| "`stj-sum-542` inexistente no pool" como diagnóstico do defeito 1 (§4 item 1) — a generalização de "nenhum pool" | **falsa** | 7 das 11 perguntas de ouro têm a 542 em algum pool, todas com posto ≤ 6: q002 (5), q031 (5), q033 (5), q034 (4→1), q035 (1), q037 (1) e q040 (6). E a lista de ausentes está incompleta: q032, q036, q038 **e q039** nunca aparecem |
| "**Não é ranking: é indexação**" (§3-A2) | **falsa** | o mesmo ponto é **rank 1 em 7 células**: q034 (denso expandido); q035 e q037 (denso e FTS expandido); q002 e q031 (FTS expandido); um dispositivo ausente do índice não pode ser o primeiro resultado |
| "3/4 falhas de `acao_penal` com o dispositivo **fora de todos os pools**" (§5-R1) | **contagem correta, causa errada** | das 4 falhas da categoria, 3 (q032, q036, q038) estão fora de todos os pools e q040 está em **#6**; a categoria tem 6 perguntas e 4 falhas (`arms_denso.json`), mas "fora do pool" não é sinônimo de "fora do índice" |

A auditoria acertou o sintoma **escopado** — para q032, q036 e q038 o dispositivo não aparece
mesmo — e errou o salto: converteu "essas 3 perguntas não têm o ouro no pool" em "é
indexação", conclusão que a tabela de §3 desmente (7 das 11 aparecem; 7 células em rank 1). O
próprio §3-A2 registra a pista que refutaria a conclusão: "a LLM pura o cita". Se o modelo sabe
*e* o ponto está no índice, o que falta é a ponte lexical entre a pergunta e o dispositivo.

**Comando** (reproduz a tabela, a contagem e a presença): o comando de §1.
**Comando** (histograma da categoria, falhas e 2/6): o comando de §3.

## 3. As 11 perguntas cujo ouro é `stj-sum-542`

Todas da categoria `acao_penal`, todas com `device_ids == ["stj-sum-542"]` — a lista é
**derivada** do JSONL pelo primeiro comando abaixo, não digitada.

| qid | split | frase-gatilho na pergunta | expande? | denso cru | denso exp. | FTS cru | FTS exp. |
| --- | --- | --- | --- | ---: | ---: | ---: | ---: |
| q002 | test | *denúncia* | sim | >50 | **5** | >50 | **1** |
| q031 | dev | *denúncia* | sim | >50 | **5** | >50 | **1** |
| q032 | test | *representar* | **sim** | >50 | >50 | >50 | >50 |
| q033 | dev | *denunciar* | sim | >50 | **5** | >50 | **5** |
| q034 | test | *denúncia* + *lesão corporal* | sim | **4** | **1** | 13 | **5** |
| q035 | dev | *denunciar* | sim | >50 | **1** | >50 | **1** |
| q036 | test | *queixa* | **sim** | >50 | >50 | >50 | >50 |
| q037 | dev | *denunciar* | sim | >50 | **1** | >50 | **1** |
| q038 | test | *autorizar* | **sim** | >50 | >50 | >50 | >50 |
| q039 | dev | *boletim* | **não** | >50 | >50 | >50 | >50 |
| q040 | test | *ação é pública* | **não** | **6** | **6** | >50 | >50 |

Leitura: **7** aparecem em algum pool, **4** nunca; o melhor posto entre as 7 é ≤ 6. Das 7,
**5** só aparecem na variante expandida (q002, q031, q033, q035, q037), 1 aparece nas duas
(q034) e 1 aparece nas duas em #6 (q040). Das 5 que expandem e aparecem, **nenhuma passa do
posto 5** no denso expandido.

**Nota de 2026-11-25 (item 1.3b).** A coluna *expande?* reflete a regra vigente: os gatilhos
restritos de *representar*, *queixa* e *autorizar* entraram em `src/retrieve/query.py`, e q032,
q036 e q038 passaram de "não" para "sim". **As quatro colunas de posto são a medição ANTERIOR ao
item 1.3b**; o efeito da regra nova sobre os postos é **NÃO MEDIDO** (exige encoder e Qdrant
quentes, §9) — nada nesta tabela foi estimado, reprojetado ou remedido.

**Comando** (deriva as 11 perguntas do `questions_150.jsonl` — contagem, ids e categoria):

```powershell
.venv\Scripts\python.exe -c "import json;q=[json.loads(l) for l in open('data/eval/questions_150.jsonl',encoding='utf-8') if l.strip()];g=[x['id'] for x in q if x['device_ids']==['stj-sum-542']];print(len(g),g);print('categorias',sorted({x['categoria'] for x in q if x['id'] in g}))"
```

Saída: `11 ['q002', 'q031', 'q032', 'q033', 'q034', 'q035', 'q036', 'q037', 'q038', 'q039', 'q040']`
e `categorias ['acao_penal']`.

**Comando** (tabela e contagem; usa a lista derivada acima): o comando de §1.
**Comando** (quais expandem):

```powershell
.venv\Scripts\python.exe -c "import json;from src.retrieve.query import expand_legal_query as e;Q=['q002','q031','q032','q033','q034','q035','q036','q037','q038','q039','q040'];q={x['id']:x for x in map(json.loads,open('data/eval/questions_150.jsonl',encoding='utf-8'))};[print(i,e(q[i]['pergunta'])!=q[i]['pergunta'].strip()) for i in Q];print('expandem',[i for i in Q if e(q[i]['pergunta'])!=q[i]['pergunta'].strip()])"
```

Saída (medida em 2026-11-25, depois do item 1.3b): `expandem ['q002', 'q031', 'q032', 'q033',
'q034', 'q035', 'q036', 'q037', 'q038']` — 9, contra 6 antes do item (sem q032, q036 e q038).

**Fonte e validação do artefato.** O pool é uma lista de pares `(device_id, norm_version_id)`
por pergunta, variante (`raw`/`expanded`) e fonte (`dense`/`fts`), 50 itens cada (o teste 2
confere esse tamanho em todas as 110 entradas); o
segundo campo é `norm_version_id`, **não** score
(`scripts/sweep_retrieval.py:45-46`), então recalcular "score" a partir dele é erro. A
variante `expanded` é literalmente `expand_legal_query(pergunta)`
(`scripts/sweep_retrieval.py:85-86`). O arquivo não tem gerador versionado:
`scripts/sweep_retrieval.py:231` grava em `data/eval/_pools.json` por padrão, logo
`_pools_150.json` foi gerado com `--pools-cache` manual e é **derivado, não reproduzível
sem índice quente**. Por isso o teste 7 existe:

```powershell
.venv\Scripts\python.exe -c "import json;from src.eval.metrics import recall_at_k as R;d=json.load(open('data/eval/_pools_150.json',encoding='utf-8'));q={x['id']:x for x in map(json.loads,open('data/eval/questions_150.jsonl',encoding='utf-8'))};t=lambda k:round(sum(R([a for a,_ in d[i]['expanded']['dense'][:k]],q[i]['device_ids'],k) for i in d)/len(d),4);s=json.load(open('data/eval/sweep_retrieval.json',encoding='utf-8'));z=[x for x in s if x['name']=='dense__no_cap'][0];print('n',len(d),'r10',t(10),'r50',t(50),'sweep_r10',z['recall_at_10'],'sweep_r50',z['recall_at_50'])"
```

Saída: `n 110 r10 0.7758 r50 0.9045 sweep_r10 0.7758 sweep_r50 0.7758`. O R@10 do pool fecha
com `dense__no_cap`; o R@50 fecha com o 0,905 da auditoria §2.2 ("denso, sem teto"). O
`sweep_r50` igual a 0,7758 **não** é contradição: o sweep trunca a lista em
`max_devices=10` (`scripts/sweep_retrieval.py:190`), então o `recall_at_50` dele é o
próprio `recall_at_10`.

**Comando** (corte `test[:40]`, histograma da categoria e 2/6):

```powershell
.venv\Scripts\python.exe -c "import json;from collections import Counter;a=json.load(open('data/eval/arms_denso.json',encoding='utf-8'));q=[x for x in map(json.loads,open('data/eval/questions_150.jsonl',encoding='utf-8')) if x['split']=='test'][:40];A=[x for x in q if x['categoria']=='acao_penal'];print('n',len(q),'cats',dict(Counter(x['categoria'] for x in q)));print('acao',[x['id'] for x in A]);print('gold',{x['id']:x['device_ids'] for x in A});print('arms',a['questions'],a['arms']['rag_denso']['by_category']['acao_penal']['count'],round(a['arms']['rag_denso']['by_category']['acao_penal']['recall_at_10'],4));print('falhas',sorted(set(a['arms']['rag_denso']['failures'])&{x['id'] for x in A}))"
```

Saída: `n 40 cats {'acao_penal': 6, 'medida_protetiva': 17, 'servicos': 7, 'emergencia': 2, 'fora_do_corpus': 3, 'prazo': 5}`; `acao ['q002', 'q032', 'q034', 'q036', 'q038', 'q040']` (o `gold` de cada uma é `['stj-sum-542']`); `arms 40 6 0.3333`; `falhas ['q032', 'q036', 'q038', 'q040']`.

O histograma do corte bate, nas 6 categorias, com o de `arms_denso.json`, e as 6 perguntas de `acao_penal` são exatamente as 6 do split `test` cujo ouro é `stj-sum-542` — identificar o corte é derivação, não suposição. Quatro falham, logo `2/6 = 0,3333`.

## 4. H1 — ingestão/identidade: **REFUTADA**

(a) O dispositivo existe na semente versionada, está vigente e tem ponto no Qdrant.
(b) `scripts/load_parsed_corpus.py:13,31-32` anexa `data/seed/stj-sumulas.jsonl` ao corpus
carregado; não existe — nem deve existir — `data/processed/stj-sumulas.jsonl`.
(c) O ponto aparece em 17 pools, inclusive nas 7 perguntas de ouro da tabela de §3.
(d) O irmão `stj-sum-600`, mesma origem e mesmo seed, aparece em **27** pools.

Se o seed fosse o problema, o desempate aceitável seria "não carregou". Mas a semente carrega,
o ponto tem vetor, e o mesmo vetor é primeiro colocado quando a consulta traz o vocabulário
certo (§6).

**Comando** (campos da semente):

```powershell
.venv\Scripts\python.exe -c "import json;[print(r['device_id'],r['vigencia_status'],r['vigencia_inicio'],r['qdrant_point_id']) for r in map(json.loads,open('data/seed/stj-sumulas.jsonl',encoding='utf-8'))]"
```

Saída: `stj-sum-542 vigente 2015-08-31 f50bce10-9320-5aa3-8916-38bf78c0dea0` e a linha do 600.

**Comando** (542 e sibling, em quantos pools cada um aparece):

```powershell
.venv\Scripts\python.exe -c "import json;d=json.load(open('data/eval/_pools_150.json',encoding='utf-8'));c=lambda s:sum(any(x==s for v in ('raw','expanded') for l in ('dense','fts') for x,_ in e[v][l]) for e in d.values());print('542',c('stj-sum-542'),'600',c('stj-sum-600'))"
```

Saída: `542 17 600 27`.

## 5. H2 — representação/contexto determinístico: **REFUTADA**

`texto_indexacao` é `contexto + "\n" + texto_literal` (`src/index/chunk.py:320`). Para a
542 são **7 palavras de contexto contra 19 de literal** — `7/26 = 0,2692`.

A mediana é medida sobre as **4.991 linhas do corpus carregado** — as 4 fontes que
`load_parsed_corpus.py` carrega por padrão + o seed —, **não** sobre os **4.959 chunks
indexados**: o índice denso `devices_qdrant_dense_current` tem 4.959 pontos, um por
`(device_id, norm_version_id)` (`src/index/chunk.py:5-6`; o número de pontos está em
`docs/reviews/benchmark-consolidado.md:14`; comando no fim desta seção), e as duas contagens não
são o mesmo conjunto. O `n = 4991` é o do conjunto que o comando da mediana lê.

Sobre essas 4.991 linhas a mediana é `0,3721`: a 542 fica no percentil **22,4%**, isto é,
0,2238 do corpus carregado tem `share` *menor* que o dela — ela é **menos** dominada por
contexto do que a maioria do corpus, não mais.

O argumento decisivo não é o número, é a consequência: se a representação tivesse apagado o
sinal, o mesmo ponto não seria primeiro colocado para q035 e q037 com o mesmo texto indexado.
Contexto determinístico é hipótese morta duas vezes — pela medida e pela refutação empírica.

Nota de composição: `data/processed` tem outros arquivos além das 4 fontes. A mediana é a
mesma nas duas composições de **linhas** — `0,3721` com as 4 fontes + seed (`n = 4991`) e com
todos os arquivos + seed (`n = 9885`) —, mas o comando da mediana usa exatamente as 4 fontes
que o loader carrega por padrão, para que `n` seja auditável. O comando "duas composições de
linhas", abaixo, recalcula as duas.

**Comando** (mediana e percentil sobre as linhas carregadas):

```powershell
.venv\Scripts\python.exe -c "import json,statistics as st;w=lambda r:(len(r['contexto'].split()),len(r['texto_literal'].split()));S=[json.loads(l) for l in open('data/seed/stj-sumulas.jsonl',encoding='utf-8')];R=[json.loads(l) for f in ('lmp','cp','cpp','cnj-rc-5-2020') for l in open('data/processed/'+f+'.jsonl',encoding='utf-8')]+S;sh=[c/(c+t) for c,t in map(w,R)];m=[r for r in S if r['device_id']=='stj-sum-542'][0];c,t=w(m);print('542',c,t,round(c/(c+t),4),'n',len(sh),'mediana',round(st.median(sh),4),'frac',round(sum(v<c/(c+t) for v in sh)/len(sh),4),'pct',round(100*sum(v<c/(c+t) for v in sh)/len(sh),1))"
```

Saída: `542 7 19 0.2692 n 4991 mediana 0.3721 frac 0.2238 pct 22.4`.

Este comando depende de `data/processed/{lmp,cp,cpp,cnj-rc-5-2020}.jsonl`, diretório
**gitignored** (`.gitignore:24`). Em clone limpo ele falha com `FileNotFoundError` (exit
1): a mediana `0,3721` e o percentil `22,4%` são **âncoras medidas neste host**, e o teste 3,
sem o corpus, usa a constante em vez de recalcular — dependência declarada em §9.

**Comando** (duas composições de linhas: 4 fontes + seed e todos os arquivos + seed):

```powershell
.venv\Scripts\python.exe -c "import json,statistics as st;from pathlib import Path;S=Path('data/seed/stj-sumulas.jsonl');R=lambda ps:[json.loads(l) for p in ps for l in open(p,encoding='utf-8') if l.strip()];sh=lambda rs:[len(r['contexto'].split())/(len(r['contexto'].split())+len(r['texto_literal'].split())) for r in rs if (r['contexto']+r['texto_literal']).strip()];a=R([Path('data/processed')/(s+'.jsonl') for s in ('lmp','cp','cpp','cnj-rc-5-2020')]+[S]);b=R(sorted(Path('data/processed').glob('*.jsonl'))+[S]);print('4fontes+seed',len(a),round(st.median(sh(a)),4),'| todos+seed',len(b),round(st.median(sh(b)),4))"
```

Saída: `4fontes+seed 4991 0.3721 | todos+seed 9885 0.3721`.

**Comando** (tamanho do índice denso e do corpus no Postgres):

```powershell
.venv\Scripts\python.exe -c "import json;d=json.load(open('data/eval/benchmark_production.json',encoding='utf-8'));print(d['generated_at'],d['database'],d['qdrant'])"
```

Saída: `2026-11-07T22:44:17.382755+00:00 {'device_versions': 4959, 'devices': 4938} {'collection': 'devices_qdrant_dense_current'}`.
O registro é de 2026-11-07, e a coleção é a mesma citada acima: o índice tem **4.959** pontos,
não as **4.991** linhas que a mediana percorre. Chamar `0,3721` de "mediana do corpus
indexado" misturaria os dois conjuntos; o doc diz "corpus carregado".

## 6. H3 — vocabulário da consulta: **CONFIRMADA**

A regra 1 de expansão (`src/retrieve/query.py:177-182`) dispara em
`\bden[úu]nci(a|ar|ou|ando)\b` e anexa *"ação penal pública incondicionada representação prazo
12 meses lesão corporal violência doméstica"*. A correlação com a tabela de §3 é perfeita:

- **6/6** perguntas com `denunci*` ficam em posto ≤ 5 no denso expandido (q002, q031, q033,
  q034, q035, q037);
- **4/5** perguntas sem `denunci*` nunca aparecem (q032, q036, q038, q039), e a 5ª (q040)
  aparece em **#6** por sobreposição literal.

A ponte é lexical e mensurável. Comparando os termos do FTS da pergunta **crua** com
`search_text` — o campo de onde o Postgres gera o `search_vector`
(`migrations/001_init.sql:120-122`) —, na tokenização de `src/textnorm.py:281`: **9 das 11
perguntas têm zero termo em comum** (q002, q031, q032, q033, q035, q036, q037, q038, q039);
q034 compartilha `lesao`/`corporal` e q040 compartilha `acao`/`publica`. Esses são
exatamente os dois casos em que a 542 aparece na variante crua — e os únicos. O mesmo resultado
sai com o texto do denso (`contexto + "\n" + texto_literal`, `src/index/chunk.py:320`): a
interseção é idêntica nas 11, porque os termos extras desse texto (`superior`, `tribunal`,
`justica`, `relativa`) não aparecem em pergunta nenhuma; o teste 5 confere **os dois campos**,
para que o rótulo "termos do FTS" não dependa da escolha. Sem expansão, o denso só acha a 542
quando há palavra literal em comum; é isso que a expansão fabrica para `denunci*`.

Alcance da regra, medido com a regex do próprio código: **14** perguntas do dataset casam com
`denunci*`, e só **6** delas têm a 542 no ouro. A regra não é específica da 542 — é a regra
que cobre esse vocabulário de representação, e por isso funciona para essas 6.

**Comando** (alcance da regra 1):

```powershell
.venv\Scripts\python.exe -c "import json;from src.retrieve.query import _LEGAL_EXPANSIONS as E;q={x['id']:x for x in map(json.loads,open('data/eval/questions_150.jsonl',encoding='utf-8'))};m=[i for i,x in q.items() if E[0][0].search(x['pergunta'])];print(len(m),'golds542',[i for i in m if 'stj-sum-542' in q[i]['device_ids']])"
```

Saída: `14 golds542 ['q002', 'q031', 'q033', 'q034', 'q035', 'q037']`.

**Comando** (sobreposição da pergunta crua com os dois campos, `search_text` e texto do denso):

```powershell
.venv\Scripts\python.exe -c "import json;from src.textnorm import build_fts_terms as b;S=[json.loads(l) for l in open('data/seed/stj-sumulas.jsonl',encoding='utf-8')];m=[r for r in S if r['device_id']=='stj-sum-542'][0];A=set(b(m['search_text']));B=set(b(m['contexto']+chr(10)+m['texto_literal']));q={x['id']:x for x in map(json.loads,open('data/eval/questions_150.jsonl',encoding='utf-8'))};Q=['q002','q031','q032','q033','q034','q035','q036','q037','q038','q039','q040'];[print(i,sorted(set(b(q[i]['pergunta']))&A)) for i in Q];print('mesmo_com_texto_do_denso',all((set(b(q[i]['pergunta']))&A)==(set(b(q[i]['pergunta']))&B) for i in Q))"
```

Saída: `[]` para as 9; `['corporal', 'lesao']` para q034; `['acao', 'publica']` para q040; e
`mesmo_com_texto_do_denso True` (`search_text` x `texto_indexacao`).

**Comando** (quais expandem): o comando de §3.

**O teste 4 depois da correção.** `test_expansao_so_dispara_com_denuncia` nasceu como a
caracterização do estado de então: foi escrito para quebrar quando o item de correção da expansão
entrasse (R1–R3 do plano, §10) — e quebrou. A quebra não foi regressão: era o sinal de que o
teste e este documento precisavam registrar o novo estado. Desde o item 1.3b ele é o **registro
do estado implementado** (9 expandem, 2 não; §10) e quebra de novo se o alcance mudar sem que o
registro seja atualizado. Os postos citados acima são a medição **anterior** ao item 1.3b: com a
regra nova q032, q036 e q038 passaram a expandir, e o efeito disso sobre os postos é **NÃO
MEDIDO** (exige índice quente, §9) — nenhum rank deste documento foi remedido.

**Comando** (tudo o que esta seção afirma): os três comandos acima mais o de §3 (quais
expandem).

## 7. q040 — a quarta falha tem outro mecanismo

q040 (*"quero entender se a ação é pública ou depende de mim"*) **não** é caso de vocabulário
carente nem de índice: a 542 está em **#6** no denso cru e em **#6** no denso expandido. Como a
deduplicação por artigo só **remove** candidatos (`src/retrieve/expand.py:49-101`), nenhum
`cap` pode empurrá-la para fora do top-10 — medido: posto 4 com `cap=1`, posto 6 com
`cap=2` e com `cap=3`.

`_question_failed` (`src/eval/run.py`, função) reprova por três critérios independentes:
ouro fora do top-10, **ou** ouro não citado, **ou** `claims_supported` com algum `False`.
Pelo pool, o primeiro critério está excluído (assumindo que o braço denso recuperou do mesmo
snapshot); os outros dois não são distinguíveis: `arms_denso.json` guarda agregados e a lista
de `failures`, não o que foi recuperado, citado e verificado por pergunta — exatamente o
buraco descrito em [diagnostico-cruzado-plano.md](diagnostico-cruzado-plano.md) §6.

**Conclusão honesta:** q040 é **P5/P6 candidato** (geração/atribuição), **não** indexação. Qual
critério disparou: **não medido** (§9).

**Comando** (posto com e sem dedupe):

```powershell
.venv\Scripts\python.exe -c "import json;from src.retrieve.expand import dedupe_by_artigo;from src.contracts import RetrievedDevice as R;d=json.load(open('data/eval/_pools_150.json',encoding='utf-8'))['q040']['expanded']['dense'];D=[R(device_id=a,norm_version_id=b,score=0.0,source='dense',texto_literal='',citacao=a) for a,b in d];print([(c,[x.device_id for x in dedupe_by_artigo(D,max_per_article=c)][:10].index('stj-sum-542')+1) for c in (1,2,3)])"
```

Saída: `[(1, 4), (2, 6), (3, 6)]`.

## 8. q039 — a quarta pergunta sem gatilho

q039 (*"a agressão some se eu não fizer boletim"*, split `dev`) tem o mesmo mecanismo das
outras três invisíveis, com um detalhe que importa para o próximo item: a regra 2
(`src/retrieve/query.py:183-187`) exige a expressão inteira *"boletim de ocorrência"*, então
`boletim` sozinho **não dispara nada**. Onde a expressão aparece inteira (3 perguntas), a regra
dispara; em q039, não.

Ela fica fora do corte de 40 (split `dev`) e por isso **não** entra no 0,33 de `acao_penal`
— é a quarta ocorrência da mesma causa, não uma quinta falha contada.

Alargar a regra para `boletim` é tentador e errado: a palavra aparece em **9** perguntas, **7**
delas de `medida_protetiva`, onde o texto correto é outro (medida protetiva independe de
boletim). Trocar um falso negativo por risco de falso positivo semântico não é ganho.

**Comando**:

```powershell
.venv\Scripts\python.exe -c "import json,re;from collections import Counter;from src.retrieve.query import _LEGAL_EXPANSIONS as E;q={x['id']:x for x in map(json.loads,open('data/eval/questions_150.jsonl',encoding='utf-8'))};b=[i for i,x in q.items() if re.search('boletim',x['pergunta'],re.I)];print('rule2_q039',bool(E[1][0].search(q['q039']['pergunta'])),'rule2_boletim',len([i for i in b if E[1][0].search(q[i]['pergunta'])]),'boletim',len(b),dict(Counter(q[i]['categoria'] for i in b)),'split_q039',q['q039']['split'])"
```

Saída: `rule2_q039 False rule2_boletim 3 boletim 9 {'medida_protetiva': 7, 'acao_penal': 2} split_q039 dev`.

## 9. Não medido

Nada nesta seção é estimado. Cada linha diz *o que não foi medido*, *por que* e *o que seria
necessário*.

| o que não foi medido | por que | o que seria necessário |
| --- | --- | --- |
| se a nova regra de expansão coloca a 542 no **top-10** das 11 perguntas (critério R4) | exige encoder (`qwen3-embedding-8b`) e Qdrant (`devices_qdrant_dense_current`) quentes; ambos desligados aqui | rodar `scripts/sweep_retrieval.py --pools-cache data/eval/_pools_afix.json` com a regra aplicada e recontar o posto; **nenhum número antes disso** |
| por que a 542 perde para outros dispositivos em q032 | depende dos cossenos do índice quente | descrever a composição do topo do pool **como observação, não como causa**; a causa só é mensurável com os scores dos vetores |
| qual dos 3 critérios de `_question_failed` reprovou q040 | não há registro por pergunta; `arms_denso.json` guarda só agregados e `failures` | `data/eval/runs/<run_id>.jsonl` com recuperado, citado e `claims_supported` (proposta em diagnostico-cruzado-plano.md §6) |
| ganho de recall da categoria depois do fix | idem stack quente | medir `recall@10` de `acao_penal` no corte com o índice quente; tratar como **critério de aceite**, não como resultado |
| posto exato da 542 acima do 50º | o artefato guarda 50 itens por variante/fonte | pool mais profundo (ou `top_k` maior no sweep) |
| se `_pools_150.json` continua representando o índice | artefato não versionado, sem hash de coleção registrado | registrar `collection`, `points` e fingerprint do corpus junto do pool (mesma proposta de §6) |
| a mediana `0,3721` e o percentil `22,4%` de §5 | dependem de `data/processed/*.jsonl`, **gitignored** (`.gitignore:24`): em clone limpo o comando de §5 falha com `FileNotFoundError` (exit 1) e o teste 3 usa a constante como **âncora**, sem recalcular | versionar um agregado mínimo (`n`, mediana, percentil) ou rodar o comando onde o corpus carregado existe |

Os ranks de §3 valem para **o snapshot** de `_pools_150.json` (2026-11-25). O teste 7 é o que
impede que esse snapshot vire folclore: se o arquivo não for ordem de posto, ou se a variante
`expanded` não for `expand_legal_query`, o R@10 e o R@50 não fecham e o teste falha.

A mediana de §5 tem a mesma natureza: é **âncora deste host**, recalculável só onde
`data/processed` existe (gitignored). Sem ele, o teste 3 passa pela constante — o teste
não mede a mediana de novo, e o doc não afirma que mede.

**Comando** (o que delimita estes "não medido"): o comando de §3 (profundidade e conteúdo do
pool) e o teste 7 (`test_pools_batem_com_o_sweep`).

## 10. Próximo passo

**A correção é na expansão, não no índice.** Três razões, na ordem em que pesam, para **não**
mexer em `src/index/chunk.py`: (1) o `content_hash` é derivado de `texto_literal` +
`contexto` (`src/ingest/models.py:436-465`), então injetar *queixa*/*representar* no texto
indexado quebraria a derivação do que é versionado; (2) o invariante declarado do chunker é
"literal text is never truncated" (`src/index/chunk.py:10-12`) e o `texto_indexacao`
representa as palavras do dispositivo — *queixa* não está na súmula; (3) o verificador compara
claims com o `texto_literal` (`src/generate/verify.py`): vocabulário a mais no índice sem
vocabulário a mais no literal só afastaria recuperado de verificado. E o custo seria reindexar
todo o corpus para resolver 4 perguntas.

| gatilho proposto | perguntas do dataset que casam | colateral |
| --- | --- | --- |
| `\brepresent` | q032 (1) | 0 |
| `\bqueixa\b` | q036 (1) | 0 |
| `\bautoriz` | q038 (1) | 0 |

Texto anexado: **o mesmo** da regra 1 — é o texto que leva a 542 a posto 1 em q035/q037, e
reusá-lo é o que torna a previsão defensável. q039 fica de fora (§8).

**Comando** (alcance dos três gatilhos):

```powershell
.venv\Scripts\python.exe -c "import json,re;q={x['id']:x for x in map(json.loads,open('data/eval/questions_150.jsonl',encoding='utf-8'))};[print(p,[i for i,x in q.items() if re.search(p,x['pergunta'],re.I)]) for p in (r'\brepresent',r'\bqueixa\b',r'\bautoriz')]"
```

Saída: `\brepresent ['q032']`, `\bqueixa\b ['q036']`, `\bautoriz ['q038']`.

**Critério de aceite, não resultado:** `stj-sum-542` no top-10 denso para **11/11**
perguntas de ouro, medido com índice quente. O que é determinístico e testável **agora** é que a
expansão passa a disparar (R1) e que não vaza para fora do alvo (R2); se isso basta para o
top-10, só a medição quente responde — §9.

**Quando a correção entrar:** `test_expansao_so_dispara_com_denuncia` quebra por desenho. No
mesmo commit, reescrever esse teste (ele vira "expande para os gatilhos de representação e não
expande para *queixa comum*") e atualizar §6 e §10 deste documento. A nota de correção em
[auditoria-rag-2026-11.md](auditoria-rag-2026-11.md) §4 item 1 aponta para cá e permanece como
registro.

**Comando** (o que sustenta esta seção): os comandos de §3 (tabela e artefato), §7 (dedupe) e o
desta seção (gatilhos).

### Nota de status — 2026-11-25 (item 1.3b)

**Implementado** em `src/retrieve/query.py`, na forma **restrita** dos três gatilhos — não nos
radicais literais da tabela acima. O literal sozinho também casa a frase que usa a mesma palavra
em outro sentido; as restrições são o que mantém as guardas de
`test_gatilho_nao_dispara_fora_do_sentido_de_acao_penal` (`tests/unit/test_query.py`) sem
expansão:

- **representar** —
  `(?<!\b[mst]e\s)(?<!\b[mst]e\s\s)(?<!\bnos\s)(?<!\bnos\s\s)(?<!\blhe\s)(?<!\blhe\s\s)\brepresent(?!ante|ativ)\w*`:
  ignora `represent*` precedido de "me"/"se"/"te"/"nos"/"lhe" como palavra inteira (o `\b`
  impede cortar "importante representar", "A parte representar…" ou "escolhe representar"), com
  um ou dois espaços, e as formas *representante*/*representativo* (*"Vou **me representar**
  sozinho no processo"*, *"Nós vamos **nos representar** sozinhos"*).
- **queixa** — `\bqueixa\b(?!\s+(?:de\s+)?(?:dor|sa[úu]de|m[ée]dic|cl[íi]nic|dermat|ginecol|psic))`:
  ignora **a lista de sete radicais imediatamente após "queixa"**, com ou sem "de" (dor, saúde,
  médica, clínica, dermatológica, ginecológica, psicológica) (*"Estou com **queixa médica"*,
  *"A **queixa clínica** é dor lombar"*); *queixa na delegacia* e *queixa-crime* continuam
  expandindo.
- **autorizar** — `(?=[\s\S]*\bautoriz\w*)(?=[\s\S]*\b(?:processo|a[çc][ãa]o)\b)`: exige
  coocorrência com processo ou ação (*"Preciso **autorizar o exame"* e *"autorizar o procedimento
  cirúrgico"* ficam fora).

**Limitações declaradas — o que estas três regras NÃO cobrem** (medido em 2026-11-26):

- **(i) 3+ espaços** (três ou mais) entre o pronome e o verbo: `\s` cobre um e as variantes
  `\s\s` cobrem dois; *"me   representar"* ainda expande (o `re` não aceita `\s+` em
  lookbehind, e normalizar espaços mudaria o texto devolvido).
- **(ii)** clínica com palavra interposta: *"queixa no posto de saúde"*, *"queixa no hospital"*,
  *"queixa na clínica"*, *"queixa com o médico"*, *"A queixa dela é dor lombar"*.
- **(iii)** *"queixa psiquiátrica"*: `psic` cobre *psicológica*, não *psiquiátrica*.
- **(iv)** sentidos não jurídicos de representar: *"A empresa vai representar o cliente"*, *"O ator
  representou o papel"*, *"A representação teatral começa às 20h"*, *"O gráfico é uma
  representação dos dados"*.
- **(v)** "processo"/"ação" genéricos: *"autorizar o processo de compra"*, *"Preciso autorizar o
  exame e a ação está atrasada"*.
- **(vi)** plural de queixa: `\bqueixa\b` não casa *"queixas"* — *"fiz queixas na delegacia"*
  não expande (falso negativo).

O texto anexado é o da regra 1, byte a byte. No dataset o alcance é o mesmo dos radicais:
delta `{q032, q036, q038}` e **43 → 46** perguntas que expandem, sem nenhuma perda; q039 segue
fora (§8). O teste de caracterização `test_expansao_so_dispara_com_denuncia` foi reescrito para
o novo estado (9 expandem; q039 e q040 não), com o nome mantido por ser o referenciado em §6.

**O ganho de recall continua NÃO MEDIDO** — depende de encoder e Qdrant quentes (§9). Os postos
de §3 são a medição **anterior** a este item, e o efeito da regra nova sobre eles é **NÃO
MEDIDO**: nenhum rank foi remedido nem reprojetado. O critério de aceite não muda: `stj-sum-542`
no top-10 denso para 11/11 com o índice quente.

