# Evidências da jornada End-to-End

Executado em 02/12/2026 10:34 -03 contra `http://localhost:8000` com `scripts/demo_e2e.py`.

| # | Cenário | HTTP | Tempo | Resultado | request_id |
|---|---|---|---|---|---|
| 1 | Saúde dos componentes | 200 | 49 ms | esperado | `8bbf8f9dfe65` |
| 2 | Pergunta por texto (RAG + multiagente) | 200 | 18636 ms | esperado | `e7fc9d6c8e9c` |
| 3 | Foto de documento (multimodal) | 200 | 39524 ms | esperado | `516bdef235b9` |
| 4 | Emergência (Segurança interrompe o fluxo) | 200 | 6 ms | esperado | `22f2ef0c8c35` |
| 5 | Pergunta fora da base (abstenção) | 200 | 6748 ms | esperado | `fc4e2c7bfc24` |
| 6 | Erro tratado: arquivo que não é foto | 415 | 3 ms | esperado | `e61302d1f2b5` |
| 7 | Erro tratado: fonte inexistente | 404 | 22 ms | esperado | `6ec99aa41650` |
| 8 | Fonte oficial da citação | 200 | 18 ms | esperado | `6a94a03faaa9` |
| 9 | Monitoramento | 200 | 2 ms | esperado | `9a1cd06af9f0` |

## 1. Saúde dos componentes

`GET /health`

```text
{"status": "ok", "database": "ok", "qdrant": "ok", "index_version": "147", "last_ingest": "2026-12-02T13:10:21.591385+00:00", "data_atualizacao_base": "2026-12-02", "capabilities": {"durable": false, "resumable": false, "web_search": false, "visao": true}}
```

## 2. Pergunta por texto (RAG + multiagente)

`POST /chat · 'Quais medidas protetivas o juiz pode aplicar ao agressor?'`

```text
emergência: False · abstenção: False · confiança: medio
citações: lmp/art22/cpt, lmp/art22/cpt/inc2, lmp/art19/par2, lmp/art19/cpt, lmp/art19/par3, lmp/art23/cpt, lmp/art22, lmp/art23
resposta: O juiz pode aplicar medidas protetivas de urgência ao agressor assim que constata a prática de violência doméstica e familiar contra a mulher. A lei diz que essas medidas podem ser aplicadas de imediato, em conjunto ou separadamente, e deixa claro que existem outras além das que lista (art. 22, caput). Uma das medidas que aparece no material que tenho disponível é o afastamento do lar, domicílio o
trilha dos agentes:
  1. seguranca → recuperacao (risco, 0 ms): sem risco imediato: segue para recuperação
  2. recuperacao → resposta (evidencia, 1089 ms): 9 dispositivo(s) por busca
  3. resposta → verificador (rascunho, 17256 ms): rascunho 1 com 8 citação(ões)
  4. verificador → orquestrador (veredito, 65 ms): aprovado (8/8 afirmações sustentadas)
  5. orquestrador → usuaria (resposta_final, 8 ms): resposta entregue com 8 citação(ões)
```

## 3. Foto de documento (multimodal)

`POST /chat/imagem · 'Quanto tempo vale essa decisão e o que ele não pode fazer?'`

```text
emergência: False · abstenção: False · confiança: medio
citações: lmp/art22
resposta: Vou responder com base na decisão que você enviou e no dispositivo da Lei Maria da Penha recuperado aqui. **Por quanto tempo vale:** a própria decisão fixa o prazo de 90 (noventa) dias e diz que as medidas podem ser prorrogadas a pedido da requerente (ou seja, a seu pedido). A decisão está datada de 20 de novembro de 2026. O texto que tenho em mãos não traz o dispositivo legal específico sobre pra
o que a Visão entendeu: medida_protetiva, confiança alta: Decisão judicial que concede medidas protetivas de urgência em favor da requerente, com base na Lei Maria da Penha.
texto lido (PII ocultada): Processo nº 0000000-00.2026.8.07.0000 Requerente: [NOME], CPF [CPF] Requerido: [NOME] Com fundamento no art. 22, incisos II e III, da Lei nº 11.340/2006 (Lei Maria da Penha), DEFIRO as seguintes medidas protetivas de urgência: a) afastamento do requerido do la
trilha dos agentes:
  1. seguranca → visao (risco, 0 ms): sem risco imediato: segue para visão
  2. visao → recuperacao (entrada_normalizada, 4944 ms): decisão de medida protetiva lida, confiança alta
  3. recuperacao → resposta (evidencia, 57 ms): 1 dispositivo(s) por citação explícita
  4. resposta → verificador (rascunho, 16618 ms): rascunho 1 com 1 citação(ões)
  5. verificador → resposta (veredito, 25 ms): reprovado (2 problema(s)): pede nova tentativa
  6. resposta → verificador (rascunho, 17856 ms): rascunho 2 com 1 citação(ões)
  7. verificador → orquestrador (veredito, 14 ms): aprovado (1/1 afirmações sustentadas)
  8. orquestrador → usuaria (resposta_final, 0 ms): resposta entregue com 1 citação(ões)
```

## 4. Emergência (Segurança interrompe o fluxo)

`POST /chat · 'socorro, ele está aqui'`

```text
emergência: True · abstenção: False · confiança: alto
citações: nenhuma
resposta: Se você está em perigo agora, ligue 190 (Polícia). Se puder, vá para um local seguro e procure uma pessoa de confiança. Não confronte o agressor. A Central de Atendimento à Mulher é o 180 (24 horas). Direitos Humanos: 100. Polícia Civil: 197. Você quer que eu te explique os direitos e os próximos passos depois?
trilha dos agentes:
  1. seguranca → orquestrador (emergencia, 0 ms): risco imediato (pedido_de_socorro): fluxo interrompido
```

## 5. Pergunta fora da base (abstenção)

`POST /chat · 'Qual o melhor investimento em ações para este ano?'`

```text
emergência: False · abstenção: True (O contexto recuperado trata exclusivamente de violência doméstica e familiar contra a mulher (Lei Maria da Penha e dispositivos correlatos) e não contém qualquer base sobre investimentos em ações. Não é possível responder sem sair do escopo e sem inventar informação.) · confiança: baixo
citações: nenhuma
resposta: Não encontrei base suficiente na minha base para responder com segurança. Isso não significa que você não tenha direito; significa que eu não tenho a fonte adequada para afirmar. Posso te encaminhar para: - Defensoria Pública do seu estado; - Central de Atendimento à Mulher — 180; - Delegacia Especializada no Atendimento à Mulher (DEAM), se houver na sua cidade. A base foi atualizada em 2026-12-02
trilha dos agentes:
  1. seguranca → recuperacao (risco, 0 ms): sem risco imediato: segue para recuperação
  2. recuperacao → resposta (evidencia, 983 ms): 10 dispositivo(s) por busca
  3. resposta → orquestrador (rascunho_rejeitado, 5757 ms): tentativa 1: abstencao
  4. orquestrador → usuaria (resposta_final, 0 ms): abstenção: O contexto recuperado trata exclusivamente de violência doméstica e familiar contra a mulher (Lei Maria da Penha e dispositivos correlatos) e não contém qualquer base sobre investimentos em ações. Não é possível responder sem sair do escopo e sem inventar informação.
```

## 6. Erro tratado: arquivo que não é foto

`POST /chat/imagem · texto em base64`

```text
HTTP 415: Envie a foto em JPEG, PNG ou WebP.
```

## 7. Erro tratado: fonte inexistente

`GET /sources/lmp/art999`

```text
HTTP 404: Dispositivo 'lmp/art999' não encontrado na versão solicitada. Confira o device_id, a versão ou a data.
```

## 8. Fonte oficial da citação

`GET /sources/lmp/art22/cpt`

```text
Lei nº 11.340/2006 (Lei Maria da Penha), art. 22, caput: Constatada a prática de violência doméstica e familiar contra a mulher, nos termos desta Lei, o juiz poderá aplicar, de imediato, ao agressor, em conjunto ou separadamente, as seguintes medidas protetivas de urgência, entre outras:
fonte: https://www.planalto.gov.br/ccivil_03/_ato2004-2006/2006/lei/l11340.htm
```

## 9. Monitoramento

`GET /monitoramento`

```text
atendimentos: 4 · desfechos: {'resposta': 2, 'emergencia': 1, 'abstencao:O contexto recuperado trata exclusivamente de violência doméstica e familiar contra a mulher (Lei Maria da Penha e dispositivos correlatos) e não contém qualquer base sobre investimentos em ações. Não é possível responder sem sair do escopo e sem inventar informação.': 1}
erros registrados: {'/chat/imagem:imagem_recusada_415': 1}
agentes: orquestrador (3 etapas, p50 0.1 ms), recuperacao (3 etapas, p50 982.9 ms), resposta (4 etapas, p50 16937.0 ms), seguranca (4 etapas, p50 0.1 ms), verificador (3 etapas, p50 25.4 ms), visao (1 etapas, p50 4944.1 ms)
configuração: {'retrieval_path': 'fallback', 'dense_backend': 'qdrant', 'embedding_provider': 'openrouter', 'llm_provider': 'openrouter', 'multiagente': True, 'vision_provider': 'auto', 'log_file': False}
```
