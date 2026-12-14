from functools import lru_cache
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from src.contracts import ModelFormatError

LOCAL_06B_GGUF = (
    r"C:\Users\tito\.cache\huggingface\hub"
    r"\models--bigdawg003--pplx-embed-v2-late-0.6b-GGUF"
)
LOCAL_9B_GGUF = (
    r"C:\Users\tito\.cache\huggingface\hub"
    r"\models--antarrb--pplx-embed-v2-late-9b-GGUF"
)

GGUF_FIELDS = ("ppx_9b_model_path", "ppx_06b_model_path", "harrier_model_path")


class Settings(BaseSettings):
    """Runtime configuration.

    The retrieval defaults below are a measured decision, not a coincidence:
    `hybrid_lexical_weight=0.2`, `max_devices_per_article=3`,
    `query_expansion=True`, `query_rewrite="none"` and
    `rerank_provider="none"` are the profile chosen by the nov/2026 benchmark.
    See docs/reviews/estrategia-recomendada.md for why each value won and how to
    re-validate it, and tests/unit/test_recommended_strategy.py, which fails when
    one of them drifts without the document.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    retrieval_path: Literal["fallback", "target"] = "fallback"
    dense_backend: Literal["pgvector", "qdrant"] = "pgvector"
    embedding_provider: Literal["harrier", "pplx", "openrouter"] = "harrier"
    embedding_model_revision: str = ""
    llm_provider: Literal["mock", "local", "api", "openrouter"] = "mock"

    max_devices: int = Field(default=10, gt=0)

    #: Cap of devices kept per article after dedupe.  One is the literal reading
    #: of docs/05 §6.7, but the gold set is device-level and an article's second
    #: paragraph is a distinct device: one slot per article drops it, and the
    #: context budget (max_devices) ends up half empty.
    max_devices_per_article: int = Field(default=3, gt=0)

    #: Weight of the lexical list in the RRF fusion.  1.0 is classic RRF; the
    #: measured value is lower because ts_rank_cd over a full question is a
    #: weak ranker and equal weights let it outvote the dense leg.
    hybrid_lexical_weight: float = Field(default=0.2, ge=0.0)

    #: Profundidade de busca: limite por fonte (densa e lexical), por
    #: subpergunta, no caminho híbrido `retrieval_path="fallback"`.
    #: 200 é o braço medido, não um chute: no sweep ao vivo (índice real, 55
    #: perguntas respondíveis do split `test`, teto por artigo 3) depth 200
    #: deu recall@10 0,6818 contra 0,6273 de depth 50 (+5,45 pp; IC95
    #: [+0,91; +10,91]; 5 ganhos, 0 perdas; McNemar p=0,0625). Evidência em
    #: `.diag/etapa5/e51/brief.md` e `docs/reviews/etapa4-sistema-vivo.md`
    #: §4; a decisão canônica fica em docs/reviews/estrategia-recomendada.md.
    #: Revalidado no pipeline de produção (max_candidates=150, 110 respondíveis):
    #: 0,6470 contra 0,6212 em 50 (+2,58 pp; IC95 [+0,76; +4,85]; McNemar p=0,031).
    #: Revalidar: `python scripts/sweep_depth.py --depths 50,200`.
    #: O caminho `target` não usa este campo: continua em TARGET_BM25_LIMIT.
    search_depth: int = Field(default=200, gt=0)

    #: Reranking of the candidate pool.  "llm" asks the configured LLM to
    #: order the top rerank_pool candidates by legal relevance; "none" keeps
    #: the fusion order.
    rerank_provider: Literal["none", "llm"] = "none"

    #: Model used only for reranking.  A reasoning model burns its whole
    #: token budget on the trace and returns no content, so a small
    #: non-reasoning model is the right tool here; empty means the main model.
    rerank_model: str = ""
    rerank_max_tokens: int = Field(default=400, gt=0)
    rerank_pool: int = Field(default=30, gt=0)
    max_context_tokens: int = Field(default=6000, gt=0)
    max_subquestions: int = Field(default=3, gt=0)
    max_agent_loops: int = Field(default=3, gt=0)

    #: Deterministic legal-vocabulary expansion of the user question (RET-02).
    #: Kept switchable so evaluation can ablate it and measure how much of the
    #: reported quality comes from the rewritten query instead of the retrieval.
    query_expansion: bool = True

    #: Query rewriting.  The deterministic rules in src/retrieve/query.py were
    #: authored against the 20-question set; "llm" replaces them with a general
    #: rewrite of the question into legal vocabulary plus subquestions.
    query_rewrite: Literal["none", "llm"] = "none"
    #: Serve ``/chat`` through the multi-agent layer (same answers, plus a trace).
    multiagent: bool = True
    #: "Qualquer lugar" no mapa de delegacias. "off" (padrão): só municípios e a lista local de
    #: regiões. "nominatim": o SERVIDOR envia o texto digitado ao OpenStreetMap (terceiro).
    geocoder: Literal["off", "nominatim"] = "off"
    query_rewrite_model: str = ""
    query_rewrite_timeout: float = Field(default=30.0, gt=0)

    database_url: str = "postgresql://app:app@localhost:5432/violencia"
    qdrant_url: str = "http://localhost:6333"

    ppx_9b_model_path: str = ""
    ppx_06b_model_path: str = ""
    harrier_model_path: str = ""
    llm_model: str = ""
    llm_base_url: str = ""
    llm_api_key: str = ""
    log_level: str = "INFO"

    # Multiagente durável (docs/12 §21.9). Desligado por padrão: o caminho legado /chat continua
    # sendo o padrão até a UI ser migrada (T11).
    multiagent_enabled: bool = False
    resumable_conversations_enabled: bool = False
    web_search_enabled: bool = False

    #: Pesquisa web (ADR-09). O modelo decisor NAO e servido como chat: ele vive na Decisions API.
    #: "perplexity" usa a API nativa, unica que documenta e devolve "search_results" com
    #: mode=web_grounding. "openrouter" usa o mesmo modelo pela alpha decisions do OpenRouter, que
    #: responde 200 mas NAO devolve evidencia (verificado em 2026-11-16) - serve para julgar
    #: evidencia ja obtida, nao para buscar.
    web_search_provider: Literal["serpapi", "perplexity", "openrouter"] = "serpapi"
    serpapi_api_key: str = ""
    serpapi_base_url: str = "https://serpapi.com"
    serpapi_engine: str = "google_light"
    serpapi_gl: str = "br"
    serpapi_hl: str = "pt"
    perplexity_api_key: str = ""
    perplexity_base_url: str = "https://api.perplexity.ai"
    web_search_model: str = "pplx-decider-v1.2"
    web_search_max_results: int = Field(default=5, ge=1, le=20)
    web_search_max_staleness: int = Field(default=86400, ge=0)
    #: SerpApi google_light mede p50 11 s e p95 44 s; 30 s cortaria a cauda.
    web_search_timeout: float = Field(default=60.0, gt=0)
    web_search_max_caracteres_pergunta: int = Field(default=500, gt=0)

    #: Lista separada por virgula de dominios oficiais aceitos como evidencia (ADR-09). Vazia
    #: significa "nao filtrar por dominio"; para produção juridica deve apontar para fontes
    #: oficiais (planalto.gov.br, stj.jus.br, cnj.jus.br, ...).
    web_search_allowlist: str = ""
    conversation_retention_days: int = Field(default=30, gt=0)
    tombstone_retention_days: int = Field(default=90, ge=0)
    run_lease_seconds: int = Field(default=60, gt=0)
    run_deadline_seconds: int = Field(default=90, gt=0)
    worker_poll_seconds: float = Field(default=2.0, gt=0)

    #: Hard cap on generated tokens; 0 means no cap.  The configured chat model
    #: spends tokens on a reasoning trace before the answer, so a small cap
    #: truncates the JSON and the answer is rejected by verification.  The
    #: reranker uses rerank_max_tokens with its own non-reasoning model.
    llm_max_tokens: int = Field(default=0, ge=0)

    #: Timeout da chamada de geração. Modelos com raciocínio explícito gastam a maior parte do
    #: tempo antes de emitir o JSON; 30 s (o default do Protocol) é pouco e vira "llm_indisponivel".
    llm_timeout: float = Field(default=90.0, gt=0)

    #: Espacamento minimo entre duas chamadas de geracao, em segundos; 0 desliga. Existe para
    #: rodar contra camada gratuita com cota por minuto (3 RPM = 20 s): a espera acontece antes
    #: do pedido, entao o cliente fica dentro da cota em vez de brigar com o 429.
    llm_min_interval_seconds: float = Field(default=0.0, ge=0.0)

    openrouter_api_key: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_model: str = "openai/gpt-4o-mini"
    openrouter_embedding_model: str = "openai/text-embedding-3-small"
    openrouter_embedding_dimensions: int = Field(default=1024, gt=0)
    openrouter_batch_size: int = Field(default=32, gt=0)
    openrouter_timeout: float = Field(default=60.0, gt=0)
    openrouter_max_retries: int = Field(default=2, ge=0)
    #: Sent as provider.data_collection on every chat and embedding request.
    #: Deny is the default because the chat text is the victim's own question.
    openrouter_data_collection: Literal["deny", "allow"] = "deny"

    #: Default True is deliberate: the question either leaves with zero retention
    #: declared or the call fails loudly (a provider without a ZDR endpoint answers
    #: 404, which OpenRouter free endpoints do).  Failing open would leak the
    #: question with no control and no warning, which is what D6 forbids.
    #: False is the explicit opt-out for free/throwaway endpoints; None means
    #: "do not send the key at all" and is only reachable programmatically.
    openrouter_zdr: bool | None = True
    openrouter_site_url: str = ""
    openrouter_app_name: str = ""
    openrouter_query_instruction: str = ""

    #: Comma-separated provider allow-list for the OpenRouter request body, e.g.
    #: "deepinfra/fp8".  Pinning the provider removes the run-to-run variance of
    #: whoever the gateway happens to route to, and an empty value keeps the
    #: gateway's own routing.
    openrouter_provider_only: str = ""

    audio_studio_url: str = ""
    audio_studio_api_key: str = ""
    audio_studio_runpod_api_key: str = ""
    audio_studio_timeout: float = Field(default=300.0, gt=0)

    #: Agente de Visão (Semana 5). "auto" usa o OpenRouter quando LLM_PROVIDER=openrouter e o
    #: leitor simulado nos demais casos; "desligado" faz o envio de foto responder com o pedido
    #: de digitar a pergunta.
    vision_provider: Literal["auto", "mock", "openrouter", "desligado"] = "auto"
    #: Precisa ser um modelo que aceite imagem no OpenRouter.
    openrouter_vision_model: str = "openai/gpt-4o-mini"
    vision_timeout: float = Field(default=60.0, gt=0)

    @model_validator(mode="after")
    def reject_gguf_models(self) -> "Settings":
        for field in GGUF_FIELDS:
            value = getattr(self, field)
            if value and value.lower().endswith(".gguf"):
                raise ModelFormatError(
                    f"{field}={value!r} is a GGUF (llama.cpp) artifact; "
                    "sentence-transformers cannot load it. "
                    "Point the setting at a safetensors model directory or use the fallback path. "
                    f"Local GGUF artifacts: {LOCAL_06B_GGUF} and {LOCAL_9B_GGUF}."
                )
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
