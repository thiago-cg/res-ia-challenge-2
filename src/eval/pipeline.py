"""Adapter from the chat pipeline to the evaluation harness (EVA-02/E2.2)."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator, Mapping
from datetime import date
from typing import Any, Protocol

from src.contracts import Answer, QueryFacts
from src.eval.run import PipelineResult
from src.generate.prompt import PROMPT_VERSION

# --- motivos: strings estaveis que apontam o lugar no codigo que impede a medicao ---
MOTIVO_POOL = (
    "recuperacao nao expoe listas por fonte: Recuperacao (src/services/retrieval.py:66) "
    "devolve so os dispositivos escolhidos e hybrid_search funde dense+fts antes de "
    "devolver (_fallback_candidates, src/retrieve/hybrid.py:101,109-140)"
)
MOTIVO_TRAIL_POOL = (
    "o trail de agentes registra apenas elapsed_ms por passo (src/agents/base.py:45-78); "
    "a recuperacao inteira cabe em um passo e nao ha contagem por fonte"
)
MOTIVO_CONTEXT = (
    "context_ids e calculado dentro de _generate (src/api/main.py:605-612) no "
    "single-agent e em _write_and_verify (src/agents/orchestrator.py:98-105) no "
    "multiagente, e nao volta no PipelineResult; retrieved_ids e pre-enquadramento e "
    "pode ser truncado"
)
MOTIVO_LATENCIA = (
    "o produtor do trace nao entregou nenhuma etapa medida: o cronometro por etapa existe "
    "no caminho de producao (answer_traced, src/api/main.py) e um trace sem medicao nao "
    "e evidencia de latencia"
)

# Campos tipados de records.Trace que o adaptador sempre emite (nulos quando ausentes)
# e as chaves de identidade preservadas quando um trail as carrega.
_TYPED_KEYS = ("index", "expansion", "retrieval", "context", "latency_ms")
_IDENTITY_KEYS = ("prompt_version", "model")
_STEP_FIELDS = ("agent", "to", "kind", "decision", "elapsed_ms")
_GENERATE_AGENT = "resposta"
_VERIFY_AGENT = "verificador"
_MAX_SALTOS = 3


class ChatPipeline(Protocol):
    def answer(self, message: str, facts: QueryFacts | None = None) -> Any: ...


def make_eval_pipeline(
    pipeline: ChatPipeline,
) -> Callable[[Mapping[str, Any]], PipelineResult]:
    """Wrap a chat pipeline in the mapping contract used by ``run_eval``.

    The adapter is the transport between the pipeline and the sidecar (E2.2):
    it prefers ``answer_traced`` when the pipeline exposes it (never calling
    both methods), converts the agents' trail into ``records.Trace`` with an
    explicit mapping, and fills the honest minimum of the single-agent path.
    A pipeline with nothing observable keeps the legacy contract (``trace is
    None``).  A pipeline whose ``answer_traced`` result diverges from
    ``answer`` must bring its own parity test: the adapter cannot know.
    """

    def run(question: Mapping[str, Any]) -> PipelineResult:
        qid = str(question.get("id") or "<sem-id>")
        message = str(question.get("pergunta", ""))
        facts = facts_from_question(question)
        started = time.perf_counter()

        traced = getattr(pipeline, "answer_traced", None)
        if callable(traced):
            outcome = traced(message, facts)
            result = getattr(outcome, "result", outcome)
            bruto = getattr(outcome, "trace", None)
            origem = "answer_traced"
        else:
            result = pipeline.answer(message, facts)
            bruto = getattr(result, "trace", None)
            origem = "pipeline" if bruto is not None else "adaptador"
        latency_ms = (time.perf_counter() - started) * 1000.0

        answer: Answer = result.answer
        abstained = bool(answer.abstencao)
        emergency = bool(result.emergencia)
        controle = "guardrail" if emergency else ("abstencao" if abstained else "medido")

        trace = as_record_trace(bruto, qid=qid)
        if trace is not None or _settings_of(pipeline) is not None or _llm_of(pipeline) is not None:
            trace = com_identidade(
                dict(trace or {}), pipeline=pipeline, controle=controle, origem=origem
            )

        return PipelineResult(
            retrieved_ids=tuple(result.retrieved_ids),
            answer=answer.resposta,
            latency_ms=latency_ms,
            emergency=emergency,
            citations=[citation.device_id for citation in answer.citacoes],
            abstained=abstained,
            claims_supported=(
                [] if abstained or emergency else list(getattr(result, "claims_supported", ()))
            ),
            trace=trace,
        )

    return run


def as_record_trace(value: Any, *, qid: str) -> dict[str, Any] | None:
    """Normaliza um trace em dict validavel por ``records.Trace`` (ou None).

    So o container e julgado aqui: a forma de ``retrieval/context/latency_ms``
    e do ``Trace.model_validate`` dentro de ``_record_for``, que ja nomeia a
    pergunta (``trace inválido em ...``).  ``None`` significa "o pipeline nao
    tinha nada a declarar" (retrocompatibilidade); um container desconhecido e
    bug de integracao e para a rodada em vez de gravar um registro que mente.
    """

    if value is None:
        return None
    if isinstance(value, Mapping):
        if _looks_like_trail(value):
            trace = trace_dos_agentes(value, prompt_version=None, model=None)
            for key in _IDENTITY_KEYS:
                if key in value:  # o produtor vence, inclusive um None declarado
                    trace[key] = value[key]
            return trace
        return dict(value)
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return dict(dump(mode="json"))
    steps = getattr(value, "steps", None)
    trace_id = getattr(value, "trace_id", None)
    if steps is not None and trace_id is not None:
        return trace_dos_agentes(value, prompt_version=None, model=None)
    raise ValueError(f"trace incompatível em {qid}: {type(value).__name__}")


def trace_dos_agentes(
    trace: Any, *, prompt_version: str | None, model: str | None
) -> dict[str, Any]:
    """Converte o trail (``TraceStep``) no schema de ``records.Trace``.

    Mapeamento explicito: so ``resposta`` alimenta ``latency_ms.generate`` e so
    ``verificador`` alimenta ``latency_ms.verify`` (somas: um passo por
    tentativa).  O passo ``recuperacao`` cobre expand+embed+search+fuse+rerank
    e por isso vai para ``agents.por_agente_ms`` e nunca para
    ``latency_ms.search``: a latencia tipada fica nula onde nao foi medida.
    ``index/expansion/retrieval/context`` sao nulos: o trail nao os carrega.
    """

    trace_id, raw_steps = _trail_parts(trace)
    steps = [_step_dict(step) for step in raw_steps]
    por_agente: dict[str, float] = {}
    generate = 0.0
    verify = 0.0
    mediu_generate = False
    mediu_verify = False
    for step in steps:
        elapsed = step["elapsed_ms"]
        if not isinstance(elapsed, (int, float)) or isinstance(elapsed, bool):
            continue
        ms = float(elapsed)
        agent = step["agent"]
        if isinstance(agent, str):
            por_agente[agent] = por_agente.get(agent, 0.0) + ms
        if agent == _GENERATE_AGENT:
            generate += ms
            mediu_generate = True
        elif agent == _VERIFY_AGENT:
            verify += ms
            mediu_verify = True

    latency: dict[str, float | None] | None = None
    if mediu_generate or mediu_verify:
        # Nunca {}: um LatencyTrace vazio faria o diagnostico dizer "medido"
        # com todas as etapas nulas (N3).  Sem generate nem verify, None.
        latency = {
            "expand": None,
            "embed": None,
            "search": None,
            "fuse": None,
            "generate": generate if mediu_generate else None,
            "verify": verify if mediu_verify else None,
        }

    out: dict[str, Any] = {
        "index": None,
        "expansion": None,
        "retrieval": None,
        "context": None,
        "latency_ms": latency,
        "agents": {
            "trace_id": trace_id,
            "n_steps": len(steps),
            "steps": steps,
            "por_agente_ms": por_agente,
        },
    }
    if prompt_version is not None:
        out["prompt_version"] = prompt_version
    if model is not None:
        out["model"] = model
    return out


def com_identidade(
    trace: dict[str, Any],
    *,
    pipeline: Any,
    controle: str,
    origem: str,
) -> dict[str, Any]:
    """Acrescenta prompt_version/model/controle/nao_disponivel SEM sobrescrever.

    A identidade que o produtor entregou vence (o adaptador nao pode reivindicar
    um modelo que nao respondeu).  Todo campo tipado que fica nulo e nomeado em
    ``nao_disponivel`` com o motivo e o ``arquivo:linha`` que impede a medicao:
    nada e estimado.  ``latency_ms`` e o unico tipado em que o produtor pode
    entregar medicao parcial: basta uma etapa cronometrada para o motivo de nao
    medido nao ser escrito (as etapas nulas do mapping continuam nulas, nunca
    zero).
    """

    out = dict(trace)
    for key in _TYPED_KEYS:
        out.setdefault(key, None)
    if "prompt_version" not in out and _settings_of(pipeline) is not None:
        out["prompt_version"] = PROMPT_VERSION
    if "model" not in out:
        model = _model_name(pipeline)
        if model is not None:
            out["model"] = model
    out.setdefault("controle", controle)
    out.setdefault("trace_origem", origem)

    motivos: dict[str, str] = {}
    existente = out.get("nao_disponivel")
    if isinstance(existente, Mapping):
        motivos.update({str(key): str(value) for key, value in existente.items()})
    # Um trace com "retrieval" mas sem pool nao mediu o pool: omitir o motivo ali
    # faria um produtor incompleto passar por medido.  O texto depende de COMO o
    # pipeline foi observado, nao do nome do metodo: o trail de agentes nao carrega
    # pool por desenho (MOTIVO_TRAIL_POOL); o single-agent instrumentado pode medir
    # e nao mediu (MOTIVO_POOL).
    retrieval = out.get("retrieval")
    pool_medido = isinstance(retrieval, Mapping) and bool(retrieval.get("pool"))
    if not pool_medido:
        usou_trail = isinstance(out.get("agents"), Mapping)
        motivos.setdefault(
            "retrieval.pool", MOTIVO_TRAIL_POOL if usou_trail else MOTIVO_POOL
        )
    if out.get("context") is None:
        motivos.setdefault("context", MOTIVO_CONTEXT)
    if not _latencia_medida(out.get("latency_ms")):
        motivos.setdefault("latency_ms", MOTIVO_LATENCIA)
    if motivos:
        out["nao_disponivel"] = motivos
    return out


#: As seis etapas que `records.LatencyTrace` tipa.  Chave fora desta lista nao
#: sobrevive a validacao do registro, entao nao pode suprimir o motivo de "nao
#: medido" (achado A2 da avaliacao do E4.3).
_LATENCY_KEYS = ("expand", "embed", "search", "fuse", "generate", "verify")


def _latencia_medida(latency: Any) -> bool:
    """True quando o produtor entregou ao menos uma etapa cronometrada.

    ``None``, ``{}`` e um mapping com todas as etapas nulas entregam *nada*: ai o
    motivo e nomeado, para "nao medido" nao passar por medido (N3).  Uma unica
    etapa medida ja e medicao do produtor, e ela vence: nenhum motivo e escrito.
    Um ``LatencyTrace`` tipado (nao mapping) tambem conta (achado A3).
    """

    if latency is not None and not isinstance(latency, Mapping):
        dump = getattr(latency, "model_dump", None)
        if not callable(dump):
            return False
        latency = dump()
    if not isinstance(latency, Mapping):
        return False
    return any(
        isinstance(latency.get(key), (int, float)) and not isinstance(latency.get(key), bool)
        for key in _LATENCY_KEYS
    )


def _looks_like_trail(value: Mapping[str, Any]) -> bool:
    """Trail = steps+trace_id, salvo se o produtor ja entregou medicao tipada.

    A identidade (prompt_version/model) nao desqualifica o trail: ele continua
    sendo trail e a identidade declarada e preservada na conversao (inclusive um
    None explicito).  Ja um mapping com retrieval/context/latency_ms/... e um
    trace completo do produtor: passa como veio, sem descartar nenhuma medicao.
    """

    if "steps" not in value or "trace_id" not in value:
        return False
    return not any(key in value for key in _TYPED_KEYS)


def _trail_parts(trace: Any) -> tuple[Any, list[Any]]:
    if isinstance(trace, Mapping):
        trace_id = trace.get("trace_id")
        raw = trace.get("steps") or ()
    else:
        trace_id = getattr(trace, "trace_id", None)
        raw = getattr(trace, "steps", None) or ()
    return trace_id, list(raw)


def _step_dict(step: Any) -> dict[str, Any]:
    """Os cinco campos do TraceStep, e nada mais (privacidade por construcao)."""

    if isinstance(step, Mapping):
        return {name: step.get(name) for name in _STEP_FIELDS}
    return {name: getattr(step, name, None) for name in _STEP_FIELDS}


def _settings_of(pipeline: Any) -> Any | None:
    """Settings alcancadas pelos embrulhos do pipeline, se existirem."""

    for current in _chain(pipeline):
        settings = _vars(current).get("settings")
        if settings is not None:
            return settings
    return None


def _llm_of(pipeline: Any) -> Any | None:
    """O cliente ja construido (``_llm``), nunca a property ``llm``."""

    for current in _chain(pipeline):
        llm = _vars(current).get("_llm")
        if llm is not None:
            return llm
    return None


def _model_name(pipeline: Any) -> str | None:
    llm = _llm_of(pipeline)
    if llm is None:
        return None
    model = getattr(llm, "model_name", None)
    return str(model) if model else None


def _chain(pipeline: Any) -> Iterator[Any]:
    """O pipeline e ate dois embrulhos (``pipeline``/``_pipeline``), sem ciclos."""

    current = pipeline
    seen: set[int] = set()
    for _ in range(_MAX_SALTOS):
        if id(current) in seen:
            return
        seen.add(id(current))
        yield current
        attrs = _vars(current)
        following = attrs.get("pipeline")
        if following is None:
            following = attrs.get("_pipeline")
        if following is None:
            return
        current = following


def _vars(obj: Any) -> Mapping[str, Any]:
    try:
        return vars(obj)
    except TypeError:
        return {}


def facts_from_question(question: Mapping[str, Any]) -> QueryFacts:
    """Map the eval question fields to the query facts contract."""

    return QueryFacts(
        relacao="desconhecido",
        tipo_violencia=[],
        urgencia="desconhecida",
        data_fato=_parse_date(question.get("data_fato")),
        uf=None,
    )


def _parse_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))
