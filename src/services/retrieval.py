"""Recuperação como serviço (T04).

Extraído de `LegalRAGPipeline.answer` sem mudar comportamento: a ordem das etapas, os motivos de
abstenção e o par (facts, subperguntas) que segue para a geração são idênticos aos de
`src/api/main.py:390-473` antes da extração. A suíte existente (`tests/unit/test_api.py`, 39
testes) é a caracterização que prova a equivalência.

O que este serviço **não** faz: roteamento de risco e geração de resposta. Risco é decisão de
segurança e continua fora, no chamador, antes de qualquer I/O (INV09).
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from src.config import Settings
from src.contracts import (
    CitationResolution,
    QueryFacts,
    QueryPlan,
    RetrievedDevice,
)
from src.index.embed import Encoder
from src.retrieve.citations import CitationCatalog, resolve_explicit_citation
from src.retrieve.expand import dedupe_by_artigo, expand_to_article
from src.retrieve.hybrid import DenseSearcher, FtsSearcher, QdrantSearcher, hybrid_search
from src.retrieve.hydrate import hydrate
from src.retrieve.query import default_facts, extract_data_fato, understand_query
from src.retrieve.rerank import MultiVectorEncoder, Rescore, rerank


def as_rerank_encoder(
    encoder: Encoder | MultiVectorEncoder | None,
) -> MultiVectorEncoder | None:
    """Só encoders com `encode_document` servem para rerank por MaxSim."""

    if encoder is None:
        return None
    if callable(getattr(encoder, "encode_document", None)):
        return encoder  # type: ignore[return-value]
    return None


@dataclass(frozen=True)
class DepsRecuperacao:
    """Dependências da recuperação, injetadas pelo chamador (nunca montadas aqui)."""

    repo: Any
    settings: Settings
    dense: DenseSearcher | None = None
    fts: FtsSearcher | None = None
    qdrant: QdrantSearcher | None = None
    encoder: Any = None
    rescore: Rescore | None = None
    catalog: CitationCatalog | None = None
    rewrite: Callable[[str], str] | None = None
    rerank_encoder: MultiVectorEncoder | None = None
    #: Liga a coleta opcional das listas por fonte (evidência, nunca insumo).
    coletar_pools: bool = False


@dataclass(frozen=True)
class Recuperacao:
    """Resultado da recuperação: ou dispositivos para gerar, ou motivo de abstenção."""

    facts: QueryFacts
    subperguntas: tuple[str, ...]
    devices: tuple[RetrievedDevice, ...] = ()
    retrieved_ids: tuple[str, ...] = ()
    abstencao: str | None = None
    explicita: bool = False
    #: Listas por fonte na ordem em que a fusão as usou; None quando a coleta
    #: está desligada (ou quando nenhuma fonte chegou a ser consultada).
    pools: Mapping[str, tuple[str, ...]] | None = None
    #: Tempo de parede medido, em milissegundos, por etapa desta recuperação:
    #: `expand`, `search`, `rerank`, `hydrate` e `expand_context`.
    #: Vazio quando a recuperação não chegou a rodar nenhuma etapa.  `embed` e
    #: `fuse` nunca aparecem: os dois correm dentro de `search` e medi-los
    #: separadamente exigiria repetir a busca.
    timings: Mapping[str, float] = field(default_factory=dict)


def _iniciar(timings: dict[str, float] | None) -> float | None:
    """Instante de início da etapa, ou None quando não há medição a preencher."""

    return time.perf_counter() if timings is not None else None


def _acumular(timings: dict[str, float] | None, etapa: str, inicio: float | None) -> None:
    """Soma o trecho em milissegundos ao total da etapa; nunca estima.

    O valor é o relógio de parede real de `time.perf_counter`: uma etapa que
    roda em duas tentativas (hidratação do pool e do contexto) acumula as duas,
    e uma etapa que falhou depois de rodar continua registrada.
    """

    if timings is None or inicio is None:
        return
    timings[etapa] = timings.get(etapa, 0.0) + (time.perf_counter() - inicio) * 1000.0


class _ColetorPools:
    """Acumula os ids por fonte, na ordem em que a fusão os entrega."""

    def __init__(self) -> None:
        self._por_fonte: dict[str, list[str]] = {}

    def __call__(self, fonte: str, ids: Sequence[str]) -> None:
        self._por_fonte.setdefault(fonte, []).extend(ids)

    def congelar(self) -> Mapping[str, tuple[str, ...]] | None:
        """Mapping imutável, ou None quando nenhuma fonte foi reportada."""

        if not self._por_fonte:
            return None
        return {fonte: tuple(ids) for fonte, ids in self._por_fonte.items()}


def recuperar(
    message: str,
    facts: QueryFacts | None,
    deps: DepsRecuperacao,
) -> Recuperacao:
    """Executa exatamente o caminho de recuperação do pipeline original.

    Cada etapa é cronometrada com `time.perf_counter` e devolvida em
    `Recuperacao.timings`: a medição é evidência e não muda nenhuma decisão.
    A ordem das chaves é a ordem em que as etapas rodam.
    """

    timings: dict[str, float] = {}
    facts = with_extracted_data_fato(message, facts)

    try:
        resolution = resolve_explicit_citation(
            message,
            catalog=deps.catalog,
            data_fato=facts.data_fato if facts else None,
        )
    except Exception:
        return Recuperacao(
            facts or default_facts(), (message,), abstencao="erro_recuperacao", timings=timings
        )

    if resolution.resolved:
        base = facts or default_facts()
        try:
            explicit = explicit_devices(resolution, base, deps, timings)
        except Exception:
            return Recuperacao(base, (message,), abstencao="erro_recuperacao", timings=timings)
        if not explicit:
            return Recuperacao(
                base,
                (message,),
                abstencao="citacao_explicita_sem_versao_vigente",
                timings=timings,
            )
        return Recuperacao(
            base,
            (message,),
            devices=tuple(explicit),
            retrieved_ids=tuple(item.device_id for item in explicit),
            explicita=True,
            timings=timings,
        )

    if is_explicit_miss(resolution):
        return Recuperacao(
            facts or default_facts(),
            (message,),
            abstencao="citacao_explicita_nao_encontrada",
            timings=timings,
        )

    inicio = _iniciar(timings)
    try:
        plan = understand_query(
            message,
            facts,
            max_subquestions=deps.settings.max_subquestions,
            expand=deps.settings.query_expansion,
            llm_call=(
                deps.rewrite
                if deps.settings.query_rewrite == "llm" and deps.rewrite is not None
                else None
            ),
        )
    finally:
        _acumular(timings, "expand", inicio)

    coletor = _ColetorPools() if deps.coletar_pools else None
    inicio = _iniciar(timings)
    try:
        candidates = hybrid_search(
            plan,
            dense=deps.dense,
            fts=deps.fts,
            qdrant=deps.qdrant,
            path=deps.settings.retrieval_path,
            data_fato=plan.fatos.data_fato,
            lexical_weight=deps.settings.hybrid_lexical_weight,
            per_search_limit=deps.settings.search_depth,
            coleta=coletor,
        )
    except Exception:
        # Coleta parcial não vira evidência: sem fusão concluída não há pool.
        return _abstain_rec(plan, "falha_na_recuperacao", timings=timings)
    finally:
        # A busca inclui embed+FTS+fusão: é uma etapa só (nada de inventar
        # `embed`/`fuse`), e o tempo gasto antes de uma falha também é real.
        _acumular(timings, "search", inicio)

    pools = coletor.congelar() if coletor is not None else None
    if not candidates:
        return _abstain_rec(plan, "nenhum_dispositivo_recuperado", pools, timings=timings)

    # Reranker lê o texto legal, então o pool é hidratado antes da ordenação.
    hydrated_pool = False
    try:
        pool = list(candidates)
        if deps.rescore is not None:
            inicio = _iniciar(timings)
            try:
                pool = hydrate(pool[: deps.settings.rerank_pool], repo=deps.repo).devices
            finally:
                _acumular(timings, "hydrate", inicio)
            hydrated_pool = True
        inicio = _iniciar(timings)
        try:
            ranked = rerank(
                plan.consulta_juridica,
                pool,
                encoder=deps.rerank_encoder,
                top_k=deps.settings.max_devices,
                rescore=deps.rescore,
            )
            selected = dedupe_by_artigo(
                ranked, max_per_article=deps.settings.max_devices_per_article
            )[: deps.settings.max_devices]
        finally:
            # A etapa `rerank` inclui a seleção por artigo: é a mesma passagem
            # sobre o pool (ordenar e cortar) e separá-la não mediria nada novo.
            _acumular(timings, "rerank", inicio)
    except Exception:
        return _abstain_rec(plan, "erro_recuperacao", pools, timings=timings)

    try:
        hydrated = selected if hydrated_pool else _hidratar(selected, deps.repo, timings)
    except Exception:
        return _abstain_rec(plan, "erro_recuperacao", pools, timings=timings)
    if not hydrated:
        return _abstain_rec(plan, "contexto_incompleto", pools, timings=timings)

    expanded = expand_devices(hydrated, deps, timings)
    return Recuperacao(
        plan.fatos,
        tuple(plan.subperguntas),
        devices=tuple(expanded),
        retrieved_ids=tuple(item.device_id for item in expanded),
        pools=pools,
        timings=timings,
    )


# --------------------------------------------------------------------------- helpers movidos
def _abstain_rec(
    plan: QueryPlan,
    motivo: str,
    pools: Mapping[str, tuple[str, ...]] | None = None,
    timings: Mapping[str, float] | None = None,
) -> Recuperacao:
    """Abstenção carregando só o que já foi medido até aqui (nunca estimativa)."""

    return Recuperacao(
        plan.fatos,
        tuple(plan.subperguntas),
        abstencao=motivo,
        pools=pools,
        timings={} if timings is None else timings,
    )


def _hidratar(
    pairs: Sequence[tuple[str, int] | RetrievedDevice],
    repo: Any,
    timings: dict[str, float] | None,
) -> list[RetrievedDevice]:
    """Hidrata e registra o trecho; a hidratação roda uma vez só, não é refeita."""

    inicio = _iniciar(timings)
    try:
        return hydrate(pairs, repo=repo).devices
    finally:
        _acumular(timings, "hydrate", inicio)


def with_extracted_data_fato(message: str, facts: QueryFacts | None) -> QueryFacts | None:
    """Preenche a data do fato ausente a partir da pergunta; nunca sobrepõe o cliente."""

    if facts is not None and facts.data_fato is not None:
        return facts
    extracted = extract_data_fato(message)
    if extracted is None:
        return facts
    base = facts if facts is not None else default_facts()
    return base.model_copy(update={"data_fato": extracted})


def explicit_devices(
    resolution: CitationResolution,
    facts: QueryFacts | None,
    deps: DepsRecuperacao,
    timings: dict[str, float] | None = None,
) -> list[RetrievedDevice]:
    device_id = resolution.device_id
    if device_id is None:
        return []
    getter = getattr(deps.repo, "get_current_version_id", None)
    if getter is None:
        return []
    version = getter(device_id, facts.data_fato if facts else None)
    if version is None:
        return []
    hydrated = _hidratar([(device_id, int(version))], deps.repo, timings)
    explicit = [item.model_copy(update={"source": "explicit"}) for item in hydrated]
    return expand_devices(explicit, deps, timings)


def expand_devices(
    devices: Sequence[RetrievedDevice],
    deps: DepsRecuperacao,
    timings: dict[str, float] | None = None,
) -> list[RetrievedDevice]:
    """Expande remissões para o artigo inteiro, registrando `expand_context`."""

    inicio = _iniciar(timings)
    try:
        if not hasattr(deps.repo, "lookup"):
            return list(devices)
        try:
            return expand_to_article(devices, article_lookup=deps.repo).devices
        except Exception:
            return list(devices)
    finally:
        _acumular(timings, "expand_context", inicio)


def is_explicit_miss(resolution: CitationResolution) -> bool:
    if resolution.ambiguous:
        return True
    return resolution.reason in {
        "not_found",
        "no_catalog",
        "article_missing",
        "norm_ambiguous",
    }
