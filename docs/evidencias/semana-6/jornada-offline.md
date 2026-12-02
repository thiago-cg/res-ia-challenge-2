# Evidências da jornada End-to-End

Executado em 02/12/2026 09:47 -03 contra `http://localhost:8000` com `scripts/demo_e2e.py`.

| # | Cenário | HTTP | Tempo | Resultado | request_id |
|---|---|---|---|---|---|
| 1 | Saúde dos componentes | 200 | 28 ms | esperado | `7004dbe8cb5e` |
| 2 | Pergunta por texto (RAG + multiagente) | 200 | 92 ms | esperado | `d8886546065d` |
| 3 | Foto de documento (multimodal) | 200 | 43 ms | esperado | `ad1089c24932` |
| 4 | Emergência (Segurança interrompe o fluxo) | 200 | 9 ms | esperado | `3617ff16b3dc` |
| 5 | Pergunta fora da base (abstenção) | 200 | 13 ms | esperado | `0e0193b82a21` |
| 6 | Erro tratado: arquivo que não é foto | 415 | 3 ms | esperado | `a6844a390ef0` |
| 7 | Erro tratado: fonte inexistente | 404 | 9 ms | esperado | `dcc0462e4eed` |
| 8 | Fonte oficial da citação | 200 | 9 ms | esperado | `4679ebe0efc0` |
| 9 | Monitoramento | 200 | 3 ms | esperado | `bcb6712509a2` |

## 1. Saúde dos componentes

`GET /health`

```text
{"status": "ok", "database": "ok", "qdrant": "nao_usado", "index_version": "3", "last_ingest": null, "data_atualizacao_base": null, "capabilities": {"durable": false, "resumable": false, "web_search": false, "visao": true}}
```

## 2. Pergunta por texto (RAG + multiagente)

`POST /chat · 'Quais medidas protetivas o juiz pode aplicar ao agressor?'`

```text
emergência: False · abstenção: False · confiança: medio
citações: lmp/art22/cpt/inc3/ali-b, lmp/art22/cpt/inc3/ali-c, lmp/art22/cpt/inc3
resposta: Resposta simulada com base apenas nos dispositivos recuperados.
trilha dos agentes:
  1. seguranca → recuperacao (risco, 0 ms): sem risco imediato: segue para recuperação
  2. recuperacao → resposta (evidencia, 46 ms): 3 dispositivo(s) por busca
  3. resposta → verificador (rascunho, 19 ms): rascunho 1 com 3 citação(ões)
  4. verificador → orquestrador (veredito, 15 ms): aprovado (3/3 afirmações sustentadas)
  5. orquestrador → usuaria (resposta_final, 5 ms): resposta entregue com 3 citação(ões)
```

## 3. Foto de documento (multimodal)

`POST /chat/imagem · 'Quanto tempo vale essa decisão e o que ele não pode fazer?'`

```text
emergência: False · abstenção: False · confiança: medio
citações: lmp/art22
resposta: Resposta simulada com base apenas nos dispositivos recuperados.
o que a Visão entendeu: medida_protetiva, confiança alta: Decisão judicial que concede medidas protetivas de urgência por 90 dias.
texto lido (PII ocultada): DECISÃO · MEDIDAS PROTETIVAS DE URGÊNCIA. Requerente: [NOME], CPF [CPF]. Requerido: [NOME]. Com fundamento no art. 22, incisos II e III, da Lei nº 11.340/2006 (Lei Maria da Penha), DEFIRO: a) afastamento do requerido do lar; b) proibição de aproximação da requ
trilha dos agentes:
  1. seguranca → visao (risco, 0 ms): sem risco imediato: segue para visão
  2. visao → recuperacao (entrada_normalizada, 0 ms): decisão de medida protetiva lida, confiança alta
  3. recuperacao → resposta (evidencia, 23 ms): 1 dispositivo(s) por citação explícita
  4. resposta → verificador (rascunho, 7 ms): rascunho 1 com 1 citação(ões)
  5. verificador → orquestrador (veredito, 4 ms): aprovado (1/1 afirmações sustentadas)
  6. orquestrador → usuaria (resposta_final, 0 ms): resposta entregue com 1 citação(ões)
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
emergência: False · abstenção: True (nenhum_dispositivo_recuperado) · confiança: baixo
citações: nenhuma
resposta: Não encontrei base suficiente na minha base para responder com segurança. Isso não significa que você não tenha direito; significa que eu não tenho a fonte adequada para afirmar. Posso te encaminhar para: - Defensoria Pública do seu estado; - Central de Atendimento à Mulher — 180; - Delegacia Especializada no Atendimento à Mulher (DEAM), se houver na sua cidade.
trilha dos agentes:
  1. seguranca → recuperacao (risco, 0 ms): sem risco imediato: segue para recuperação
  2. recuperacao → orquestrador (sem_evidencia, 8 ms): sem base suficiente: nenhum_dispositivo_recuperado
  3. orquestrador → usuaria (resposta_final, 0 ms): abstenção: nenhum_dispositivo_recuperado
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

`GET /sources/lmp/art22/cpt/inc3/ali-b`

```text
Lei nº 11.340/2006 (Lei Maria da Penha), art. 22, caput, inciso III, alínea "b": contato com a ofendida, seus familiares e testemunhas por qualquer meio de comunicação;
fonte: https://www.planalto.gov.br/ccivil_03/_ato2004-2006/2006/lei/l11340.htm
```

## 9. Monitoramento

`GET /monitoramento`

```text
atendimentos: 4 · desfechos: {'resposta': 2, 'emergencia': 1, 'abstencao:nenhum_dispositivo_recuperado': 1}
erros registrados: {'/chat/imagem:imagem_recusada_415': 1}
agentes: orquestrador (3 etapas, p50 0.0 ms), recuperacao (3 etapas, p50 23.3 ms), resposta (2 etapas, p50 12.7 ms), seguranca (4 etapas, p50 0.1 ms), verificador (2 etapas, p50 9.8 ms), visao (1 etapas, p50 0.3 ms)
configuração: {'retrieval_path': 'fallback', 'dense_backend': 'desligado (sem modelo de embeddings)', 'embedding_provider': 'nenhum', 'llm_provider': 'mock', 'multiagente': True, 'vision_provider': 'mock', 'log_file': True, 'modo': 'offline'}
```
