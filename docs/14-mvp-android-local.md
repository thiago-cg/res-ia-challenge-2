# 14 — MVP Android com modelos locais

**Status:** proposta · 2026-11-18
**Base:** docs 01–11 e [estratégia recomendada](reviews/estrategia-recomendada.md)
**Natureza:** plano técnico. Não substitui revisão jurídica nem parecer de advogada(o).

---

## 1. O que o protótipo já decidiu que se transporta

O protótipo de hoje (FastAPI + Postgres + Qdrant + Streamlit) mediu o que importa.
A maior parte das decisões **sobrevive** à mudança para o celular; o que não
sobrevive é a infraestrutura, não a estratégia.

| Decisão medida | Transporta? | Por quê |
| --- | --- | --- |
| Recuperação **sem LLM no caminho da consulta** | **Sim, e é a chave** | No celular, tudo que não é o LLM custa milissegundos. O único custo real é prefill + decode. |
| Expansão determinística da consulta (+13 pts) | **Sim** | Regras puras; cabem em Kotlin sem numpy. |
| Teto de 3 dispositivos por artigo, ordem preservada | **Sim** | Reduz contexto, o recurso mais escasso no aparelho. |
| Reranker e reescrita por LLM: desligados | **Sim, com mais força** | Cada chamada extra de LLM custa segundos, não centavos. |
| Citação montada pelo sistema a partir do ID | **Sim, e fica mais importante** | O modelo nunca digita texto de lei; o aparelho renderiza do banco. |
| Roteador de risco antes do RAG | **Sim, e fica mais importante** | Precisa responder em ~100 ms, antes de o modelo sequer carregar. |
| Vigência por data do fato | **Sim** | É uma coluna no SQLite, não um serviço. |
| Qdrant + MaxSim multivector (4096d) | **Não** | 4.959 pontos não é problema de busca vetorial. |
| Postgres FTS + RRF | **Sim, como SQLite FTS5 + RRF** | Mesmo algoritmo, ~20 ms. |
| Embedding 8B/0.6B via OpenRouter | **Não no runtime** | Vetores são **pré-computados no build**; o aparelho só embeda a pergunta. |

Regra que resume a seção: **o celular não reproduz o servidor — ele recebe o
servidor já congelado.** Índice, vetores, textos legais e regras de expansão saem
do pipeline Python como artefatos versionados.

---

## 2. A conta que manda no projeto: orçamento de tokens

No servidor, latência é dominada por rede e banco. No celular, a latência é
"prefill + decode" e nada mais. Duas consequências imediatas:

1. **O contexto de 6.000 tokens do `max_context_tokens` é 8× o orçamento de um
   celular.** Um prefill de ~6.350 tokens (6.000 + `SYSTEM_PROMPT` de ~325) a
   ~120 tok/s leva ~53 s num aparelho intermediário. O MVP precisa caber em
   **~650–900 tokens de prompt**.
2. **O contrato `LLMOutput` é caro de gerar.** `resposta` + `citacoes[].afirmacao`
   + `proximos_passos` + `premissas` + `encaminhamentos` dá 200–350 tokens.
   A 15 tok/s isso é mais de 20 s de decode.

### 2.1 Contrato de saída móvel (menor, não pior)

| campo | servidor | celular | por quê |
| --- | --- | --- | --- |
| `resposta` | prosa + estrutura | prosa, ≤ 90 tokens | é o único texto que só o modelo pode escrever |
| `citacoes[].device_id` | livre entre recuperados | **enum dos IDs recuperados** | a gramática impede ID inexistente |
| `citacoes[].afirmacao` | obrigatório | **removido** | ~15 tokens cada; o app já tem o texto literal |
| `proximos_passos` | livre | ≤ 3 itens, ≤ 12 tokens | reaproveita o cartão da UI |
| `encaminhamentos` | gerado | **determinístico no app** | é dado, não geração |
| `premissas` | gerado | só quando faltou fato | condicional |
| `nivel_confianca`, `abstencao` | gerado | enum, 2–4 tokens | barato |

Resultado: ~110 tokens de saída em vez de ~300. O ganho não é "menos qualidade":
é que **tudo o que é estrutura sai do decoder e vira render do app** — a mesma
tese de D2 já registrada no `docs/README.md`.

### 2.2 Orçamento por classe de aparelho

Números-alvo, hipótese a medir no F0. Referência: ~250 tok/s de prefill e ~25
tok/s de decode para 1.7B Q4 em GPU de topo; ~120 tok/s e ~11 tok/s em CPU de
intermediário.

| etapa | Classe A (8 GB, topo) | Classe B (6 GB, intermediário) |
| --- | ---: | ---: |
| toque → decisão de risco | 30 ms | 50 ms |
| embed da pergunta (256d, int8) | 25 ms | 60 ms |
| FTS5 + varredura vetorial + RRF | 15 ms | 35 ms |
| montagem do prompt (~700 tok) | 5 ms | 5 ms |
| **prefill** | 2,2 s | 5,5 s |
| **primeiro token (TTFT)** | **~2,3 s** | **~5,6 s** |
| decode (110 tok) | 4,5 s | 10 s |
| total até a última citação | ~7 s | ~16 s |

Classe B estoura o RNF01 (≤ 8 s). A resposta não é "espere mais"; é **modo
resposta curta** (≤ 70 tokens, ~8 s) e o botão "Entender os detalhes", que
recupera e gera o restante sob demanda. Latência percebida, não total, é a
métrica do produto.

---

## 3. Arquitetura

```text
   BUILD (o servidor continua sendo o servidor)               RUNTIME (celular)
   ───────────────────────────────────────────               ─────────────────────────
   Postgres ──► corpus.db (SQLite + FTS5)  ─┐
   Qdrant   ──► vectors.int8.bin (mmap)    ─┤
   query.py ──► expansion.json             ─┼──►  APK/AAB + Asset Delivery
   schemas.py ─► llm_output.schema.json    ─┤        │
   prompt.py ──► system_prompt.txt         ─┘        ▼
                                              ┌──────────────────────────┐
   assinatura + manifest (sha256, versão) ──► │  App Kotlin (Compose)    │
                                              │  ┌────────────────────┐  │
                                              │  │ risco (regex)      │  │  ~0 ms
                                              │  ├────────────────────┤  │
                                              │  │ expansão (regras)  │  │  ~1 ms
                                              │  ├────────────────────┤  │
                                              │  │ FTS5 + vetor int8  │  │  ~40 ms
                                              │  │ + RRF + vigência   │  │
                                              │  ├────────────────────┤  │
                                              │  │ prompt (≤ 800 tok) │  │  ~5 ms
                                              │  ├────────────────────┤  │
                                              │  │ llama.cpp (GGUF)   │  │  TTFT ~2,5 s
                                              │  │ JSON via GBNF      │  │  stream
                                              │  ├────────────────────┤  │
                                              │  │ hidratação por ID  │  │  ~5 ms
                                              │  └────────────────────┘  │
                                              └──────────────────────────┘
```

Nada cruza a rede em produção. `corpus.db` tem ~6–8 MB; `vectors.int8.bin` com
256 dimensões tem **1,3 MB** (4.959 × 256 B) — memória mapeada, não carregada no
heap.

---

## 4. Decisões

| # | Decisão | Alternativas descartadas |
| --- | --- | --- |
| D10 | **Kotlin + Jetpack Compose**, nativo, single-Activity | Flutter/KMP: camada extra entre JNI e memória, sem ganho |
| D11 | **llama.cpp (GGUF) atrás de uma interface `LlmBackend`** | MediaPipe LLM Inference (descontinuado); LiteRT-LM entra como tier NPU no mesmo contrato |
| D12 | **Índice = SQLite (FTS5 + tabela de dispositivos) + varredura vetorial int8** | Qdrant/pgvector no aparelho: complexidade sem ganho |
| D13 | **Vetores pré-computados no build**; o aparelho só embeda a pergunta | Rodar o embedder na indexação: caro e desnecessário |
| D14 | **Decodificação constrangida por JSON Schema** gerado de `LLMOutput`, com `device_id` em enum | Retry + verificador: o verificador falha *depois* de pagar o decode |
| D15 | **Contrato de saída móvel** (§2.1) + teto de contexto ~800 tokens | Reusar o contrato do servidor: dobra o decode |
| D16 | **Tiering por aparelho**: 0.6B / 1.7B / 3B escolhido por RAM, SoC e benchmark local | Um modelo para todos: ou lento demais, ou pobre demais |
| D17 | **Um modelo por vez residente**; embedder descarregado após a consulta | Manter tudo: pico de RSS acima de 2 GB |
| D18 | **Eval de 150 perguntas roda no aparelho** como gate de build | Avaliar só no notebook: o número que importa é o do celular |

### D11 — por que llama.cpp primeiro

- **Decodificação constrangida** por JSON Schema (convertido em GBNF) é recurso
  de primeira classe. No servidor esse já era o ponto de falha: JSON truncado
  derrubou o `groundedness` para 0,100 numa rodada anterior.
- Build Android documentado com **NDK + KleidiAI**, `arm64-v8a`, sem OpenMP ou
  OpenSSL — um `.so` por ABI, sem vendor SDK.
- **`cache_prompt`** reaproveita o prefixo estável (sistema + regras) entre
  turnos: menos prefill, menos bateria.
- **Speculative decoding** com o modelo pequeno da mesma família como draft:
  1,5–2× no decode, que é o gargalo.
- Quantização, template de chat e hash do runtime são **pináveis** — requisito já
  assumido em `docs/features/exame-assistido/05`.

LiteRT-LM fica como segundo backend atrás da **mesma interface**
(`Backend.GPU()`, `Backend.NPU(nativeLibraryDir = ...)`, multimodal via Gemma 3n).
A escolha por aparelho é medida, não teórica.

---

## 5. Compilador de corpus (o único trabalho de servidor)

Novo script `scripts/build_mobile_assets.py`, derivado de `src/index/`:

| artefato | conteúdo | tamanho |
| --- | --- | --- |
| `corpus.db` | dispositivos, versões, vigência, `citacao`, `texto_literal`, FTS5 com `unicode61 remove_diacritics 2` | ~6–8 MB |
| `vectors.int8.bin` | float32 → int8 por vetor (escala por vetor), ordem fixa = `rowid` | 1,3 MB @256d |
| `expansion.json` | tabela determinística de `src/retrieve/query.py` materializada | < 100 KB |
| `llm_output.schema.json` | `LLMOutput.model_json_schema()` + enum de IDs por execução | < 5 KB |
| `system_prompt.txt` | versão móvel comprimida (~180 tok) | 2 KB |
| `manifest.json` | versão, data da base, sha256 de cada artefato | 1 KB |

Regras do gerador:

- **Porta de dados, não de código.** A expansão vira JSON consumido por Kotlin;
  a fonte continua sendo `query.py` com seus testes. Nenhuma regra é escrita à
  mão em duas linguagens.
- **O schema sai do Pydantic**, não de um arquivo paralelo. `model_json_schema()`
  gera a gramática; o app valida com o mesmo arquivo.
- **Nada é publicado sem hash.** `manifest.json` entra no APK; a integridade é
  verificada na primeira abertura e após cada atualização. Atualização por
  `WorkManager` com diff por `norm_id`, ≤ 24 h (RNF07).

---

## 6. Módulos Kotlin

```text
:app              navegação, Compose, tema, injeção manual
:core:corpus      corpus.db, manifesto, integridade, cifra
:core:retrieval   expansão, FTS5, varredura int8, RRF, vigência, dedupe
:core:llm         LlmBackend + LlmBackendLlama + LlmBackendLiteRt, gramática
:core:contract    JSON Schema, kotlinx.serialization, verificador
:core:safety      roteador de risco (porta direta de src/safety/risk.py)
:feature:chat     estado, streaming, cartões de fonte, abstenção, emergência
```

Dependências que **não** entram: Hilt no MVP (DI manual), Retrofit, Room — o
schema é gerado no build, não versionado por migrations do Room.

---

## 7. Uma pergunta, ponta a ponta

1. **Roteador de risco** (regex + regras, sem modelo). Se `emergencia`, renderiza
   bloco fixo com 190/180/100/197 e **não** carrega o modelo.
2. **Extração determinística** da data do fato (porta de `extract_data_fato`).
3. **Expansão** por `expansion.json`.
4. **Duas buscas em paralelo**: FTS5 (BM25) e varredura vetorial int8 sobre
   `vectors.int8.bin` mapeado. Cada uma top `search_depth` (200 por padrão) → **RRF k=60, peso lexical 0,2**.
5. **Filtro de vigência**, dedupe com teto 3 por artigo, ordem preservada.
6. **Prompt ≤ 800 tokens**: sistema comprimido + 3 dispositivos (sem
   `explicacao`, que a UI mostra na tela) + pergunta.
7. **Decodificação com gramática**: `resposta` streamada, `ids` restrito ao enum
   dos recuperados, `passos`, `confianca`.
8. **Hidratação**: `device_id` → `citacao` + `texto_literal` + vigência lidos do
   SQLite. O modelo nunca escreveu esse texto.
9. **Verificação determinística** (porta de `verify.py`): ID fora do conjunto,
   afirmação sem suporte, campo vazio → cartão de abstenção com próximo passo,
   nunca "não sei" sozinho.

---

## 8. Segurança e privacidade que só existem no celular

O aparelho muda o modelo de ameaça: ele fica na mão do agressor.

| Risco | Mitigação | Onde |
| --- | --- | --- |
| Captura de tela / prévia no recentes | `FLAG_SECURE` em todas as telas | `:app` |
| App encontrado na gaveta | Ícone e rótulo neutros ("Notas"), com opção de disfarce | `:app` |
| Notificação expõe o tema | Notificações sem conteúdo; prévia bloqueada e não configurável | `:core` |
| Histórico legível | SQLite cifrado (SQLCipher) com chave no Android Keystore | `:core:corpus` |
| Alguém abre o aparelho | Bloqueio por biometria/PIN, opcional | `:app` |
| Saída rápida | "Limpar e sair" em 2 toques, limpa a sessão e volta à home | `:feature:chat` |
| Aparelho sem modelo baixado | Emergência e fontes funcionam offline, sem o LLM | `:core:safety` |

Ganho de fundo: com inferência local, **RNF05 e D6 passam de política para
propriedade física** — a pergunta nunca sai do aparelho. Isso não dispensa
revisão jurídica; remove uma superfície de vazamento.

---

## 9. Fora do MVP

| Fora | Por quê |
| --- | --- |
| Exame assistido (vídeo/imagem) | VLM de ~2 GB + amostragem de frames = throttling térmico e RSS > 3 GB. Fica no servidor, em lote. |
| Voz | STT local e LLM disputam o mesmo aparelho e a mesma bateria. |
| Jurisprudência e doutrina | Volume 10× e licença; não muda a arquitetura. |
| Mapa de serviços | Depende de rede e de base federativa ainda em aberto (`docs/README.md` §6). |
| Multi-turno longo | Cada turno aumenta o prefill. Janela de 2 turnos, com resumo por regras. |
| Fine-tuning / LoRA | Sem ganho provado antes de medir o baseline quantizado. |

---

## 10. Gates

1. **Paridade de recuperação (JVM).** As 150 perguntas rodam num teste JVM contra
   `corpus.db`: `recall@10` dentro de ±0,02 do Python. Abaixo disso o problema é
   o port, não o modelo.
2. **Paridade de contrato.** O JSON de teste do Python valida no
   `kotlinx.serialization` e a gramática gerada aceita exatamente o mesmo
   conjunto. Falha de contrato não chega ao aparelho.
3. **Eval no aparelho.** `connectedAndroidTest` roda as 150 perguntas, grava
   `ttft_ms`, `prefill_tok_s`, `decode_tok_s`, `peak_rss`, `thermal_status` e falha
   o build se `recall@10` ou TTFT regredirem além do orçado.
4. **Soak térmico.** 20 perguntas seguidas: o decode não pode cair mais de 40%
   nem o aparelho passar de `THERMAL_STATUS_SEVERE`.
5. **Bateria.** ≤ 2% por resposta típica, medido com `BatteryManager`.

---

## 11. Fases e cronograma

| Fase | Entrega | Aceite | Dias |
| --- | --- | --- | --- |
| **F0** | `bench` de aparelho: carrega 3 GGUF, roda 20 perguntas, exporta TTFT/tok-s/RSS/térmica | modelo por classe escolhido **com número** | 3 |
| **F1** | `build_mobile_assets.py` + `manifest.json` assinado | artefatos reproduzíveis; contagens batem com o Postgres | 4 |
| **F2** | `:core:retrieval` + `corpus.db` + FTS5 + vetor int8 + RRF | gate 1 verde | 6 |
| **F3** | `:core:llm` + gramática + streaming + hidratação | gate 3 em um aparelho, TTFT no orçamento | 7 |
| **F4** | UI (adapta `docs/11` para celular) + `FLAG_SECURE` + cifra + saída rápida | J1, J3, J4 operáveis em modo avião | 5 |
| **F5** | gate 3 nos dois tiers, soak, bateria, APK assinado | critérios de aceite de §14 | 5 |

**~30 dias de um desenvolvedor**, com o servidor intocado. O maior risco não é
código: é F0 mostrar que 1.7B em português responde no orçamento — por isso F0
vem antes de qualquer UI.

---

## 12. Riscos

| Risco | Prob. | Impacto | Mitigação |
| --- | --- | --- | --- |
| 1–2B não escreve pt-BR jurídico aceitável | Média | Alto | F0 mede `groundedness` + amostra humana antes da UI; se falhar, o app vira "resposta curta + texto literal", que depende menos do modelo |
| Quantização degrada fidelidade | Média | Médio | `citation_precision` é estrutural (enum + hidratação); comparar Q4_K_M, Q5_K_M e Q8_0 só em `groundedness` |
| Throttling em sessão longa | Alta | Médio | teto de 10 s por geração; "detalhes" sempre sob demanda |
| Play não aceita o tamanho do modelo | Média | Médio | Asset Delivery on-demand + download próprio fora do Play |
| Port de regras diverge do Python | Média | Alto | expansão como **dado** (§5) + gate 1 |
| Desatualização da base | Baixa | Alto | `manifest.json` com data e hash; checagem semanal; aviso na UI (RNF07) |
| Distribuição de app jurídico | Média | Alto | aviso legal em toda resposta; revisão por defensora antes de usuária real |

---

## 13. Alternativas rejeitadas

| Alternativa | Por que não |
| --- | --- |
| Cliente fino contra a API FastAPI atual | Caminho mais rápido e o menos defensável: a pergunta da vítima sai do aparelho, contra D6/RNF05. Serve como demo, não como MVP. |
| Qdrant/pgvector embarcado | 4.959 vetores: varredura linear custa ~15 ms. Banco vetorial no celular é peso sem ganho. |
| Embedder no aparelho durante a indexação | 4.959 pontos × N tokens: horas de celular. Vetor é artefato de build. |
| Um modelo só (3B) para todo aparelho | 8 tok/s no intermediário = ~40 s por resposta. |
| MediaPipe LLM Inference | Caminho descontinuado em favor do LiteRT-LM. |
| Fine-tuning antes de medir | Semanas gastas para resolver um problema que o baseline quantizado talvez não tenha. |

---

## 14. Critérios de aceite do MVP

1. Instala e responde **em modo avião**, com zero requisição de rede.
2. `recall@10` no aparelho ≥ 0,72 (paridade com o Python, ±0,02).
3. 100% das citações renderizadas existem em `corpus.db` e estão no conjunto
   recuperado — por construção, não por verificação posterior.
4. TTFT ≤ 2,5 s na classe A e ≤ 6 s na classe B; primeira frase ≤ 2 s após o TTFT.
5. Risco imediato responde em ≤ 150 ms, **sem carregar o modelo**.
6. Abstenção ≥ 0,80 com encaminhamento sempre presente.
7. Captura de tela impossível; histórico cifrado; "limpar e sair" em 2 toques.
8. Toda resposta exibe fonte, texto literal, vigência, data da base e aviso.
9. Soak de 20 perguntas sem regressão de decode acima de 40%.
10. Revisão de advogada/defensora sobre a amostra do F0 antes de qualquer usuária.

---

## 15. Como revalidar

```powershell
# artefatos móveis a partir do Postgres
python scripts/build_mobile_assets.py --database-url $env:DATABASE_URL --out build/mobile

# paridade de recuperação (JVM, sem aparelho)
./gradlew :core:retrieval:test --tests "*ParityTest"

# no aparelho: eval + desempenho
./gradlew :app:connectedAndroidTest -Pandroid.testInstrumentationRunnerArguments.class=com.zelia.EvalRunner
```

Saída esperada em `build/mobile/eval_<device>.json`. Se um número mudar além do
ruído, atualize este documento no mesmo commit — mesma regra de
`reviews/estrategia-recomendada.md`.
