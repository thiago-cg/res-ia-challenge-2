# 15 — Deploy no Render (API + interface + banco)

**Status:** pronto para executar · 2026-12-07
**Arquivos:** [`render.yaml`](../render.yaml) · [`scripts/preparar_banco_render.sh`](../scripts/preparar_banco_render.sh)

Um único serviço web serve a API e a interface no mesmo endereço (`/app/`), então não há CORS a
configurar. O banco é um Postgres do Render com pgvector. Embeddings e LLM vão pelo OpenRouter,
sem GPU e sem modelos locais.

```text
https://calculadora-XXXX.onrender.com/        → redireciona para /app/ (calculadora)
https://calculadora-XXXX.onrender.com/health  → status do serviço
https://calculadora-XXXX.onrender.com/chat    → API
```

A Vercel continua útil para testar só a interface (modo demonstração).

## Passo a passo

1. **Criar pelo blueprint.** No Render: *New → Blueprint*, escolha o repositório e a branch. O Render
   lê o `render.yaml` e cria o banco `calculadora-db` e o serviço `calculadora`. Ele pede o valor de
   `OPENROUTER_API_KEY`: cole a chave (ela fica só no Render).
2. **Esperar o primeiro deploy.** O serviço sobe e aplica as migrações sozinho. Nesse momento a API
   responde, mas sem leis no banco: toda pergunta jurídica cai em abstenção.
3. **Carregar o banco, do seu computador.** No painel do banco, copie a *External Database URL* e rode
   na raiz do repositório:

   ```bash
   export DATABASE_URL='postgresql://...'
   export OPENROUTER_API_KEY='sk-or-...'
   bash scripts/preparar_banco_render.sh
   ```

   O script aplica as migrações, baixa e carrega as leis (`src.ingest.run --all`), gera os embeddings
   (`src.index.run --path fallback`) e carrega as delegacias. Pode rodar de novo: cada etapa pula o
   que já existe.
   **Rede bloqueia a porta 5432?** (comum em rede de universidade: `nc -vz -G 5 <host> 5432` dá
   *timed out*). Então deixe o Render carregar por dentro: em *Environment* do serviço, adicione
   `CARREGAR_BANCO=1` e salve. O serviço reinicia, roda o mesmo script em segundo plano
   (`scripts/iniciar_render.sh`) e se mantém acordado até terminar. Acompanhe em *Logs* pelo prefixo
   `[carga]`; quando aparecer `[carga] Banco pronto.`, remova a variável. Não mude o *Environment*
   durante a carga: salvar reinicia o serviço e interrompe a carga (rodar de novo é seguro).
4. **Conferir.** `/health` deve mostrar `"status": "ok"` e `"qdrant": "nao_usado"`. Depois, abra
   `/app/`, crie o código da calculadora e faça uma pergunta jurídica.

## Configuração

| Variável | Valor no Render | Por quê |
| --- | --- | --- |
| `RETRIEVAL_PATH` | `fallback` | Sem GPU e sem Qdrant |
| `DENSE_BACKEND` | `pgvector` | Busca densa no próprio Postgres |
| `EMBEDDING_PROVIDER` / `LLM_PROVIDER` | `openrouter` | Sem modelos locais |
| `OPENROUTER_EMBEDDING_MODEL` / `_DIMENSIONS` | `openai/text-embedding-3-small` / `1024` | Precisa ser igual ao usado para indexar; a coluna é `vector(1024)` |
| `OPENROUTER_API_KEY` | segredo | Pedido na criação; nunca no repositório |

Para usar o LLM já medido pela equipe (por exemplo `OPENROUTER_MODEL`, `OPENROUTER_PROVIDER_ONLY`,
`OPENROUTER_ZDR`), copie esses valores do `.env` local para *Environment* no painel do serviço.
Se trocar o modelo de **embedding**, troque nos dois lugares (Render e script) e rode o índice de novo.

Com `RETRIEVAL_PATH=fallback` e `DENSE_BACKEND=pgvector`, o `/health` não consulta o Qdrant e o
reporta como `nao_usado`. Antes, ele marcava o serviço como `degraded` por um Qdrant que essa
configuração nem usa, e a interface mostrava "Serviço parcialmente disponível".

## Limites do plano gratuito

- **O serviço dorme** depois de ~15 min sem acesso; o primeiro acesso seguinte leva ~50 s. Antes de
  apresentar, abra o link um minuto antes.
- **O banco gratuito expira em 30 dias.** Para a entrega basta; depois, recrie e rode o script de
  novo, ou passe para um plano pago.
- **Privacidade:** perguntas de vítimas passam pelo OpenRouter. Veja o aviso em
  [Rodando com OpenRouter](../README.md#rodando-com-openrouter) antes de usar com pessoas reais.
