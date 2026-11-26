"""Per-question evaluation record (item 1.2, contract v1).

One line per question in data/eval/runs/<run_id>.jsonl.  The record is
evidence, not an aggregate: every field that was not measured is None
(serialized as null) and is never invented.  metricas is null for a question
that is not answerable, because the zeros of the aggregate are an averaging
convention and not a measurement.

Contract v1: one line per question with the gold set, what the pipeline
retrieved and at which rank, the eight per-question metrics, the generation
evidence (citations, claims, abstention) and the measured latency.  A field that
was not measured is null and is never invented; a record whose "respondivel" and
"metricas" disagree is rejected, because the diagnosis counts its effective n
from "respondivel".

Contract v1 (+E2.3): two optional fields in "metricas"
(citation_groundedness, gold_citation_share).  Records written before E2.3
read with None (not measured, never 0) and SCHEMA_VERSION stays
"eval/question/v1": raising it would invalidate every existing run file.

This module never imports src.eval.run (that would be a cycle): it only owns
the schema and the JSONL IO.  The constructor that turns a harness result into
a record lives in run.py.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

SCHEMA_VERSION: Literal["eval/question/v1"] = "eval/question/v1"

# Every measured float: finite and non-negative.  NaN/inf would contaminate
# p50/p95 and the whole funnel, so they are rejected at the boundary.
MeasuredFloat = Annotated[float, Field(ge=0.0, allow_inf_nan=False)]


class RecordMetrics(BaseModel):
    """The eight harness metrics plus the two E2.3 citation metrics.

    The two new fields are None when the run did not measure them (a record
    written before E2.3), never 0.  They are left out of model_dump so the
    eight-key projection of the harness metrics stays the contract of that
    method; to_json_line, which owns the JSONL contract, writes them too.
    """

    recall_at_10: MeasuredFloat
    article_recall_at_10: MeasuredFloat
    recall_per_question: MeasuredFloat
    mrr_at_10: MeasuredFloat
    ndcg_at_10: MeasuredFloat
    citation_precision: MeasuredFloat
    citation_coverage: MeasuredFloat
    groundedness: MeasuredFloat
    citation_groundedness: MeasuredFloat | None = Field(default=None, exclude=True)
    gold_citation_share: MeasuredFloat | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def _cobertura_e_share_nao_divergem(self) -> RecordMetrics:
        if self.gold_citation_share is not None and (
            abs(self.gold_citation_share - self.citation_coverage) > 1e-12
        ):
            raise ValueError(
                "metricas: gold_citation_share e citation_coverage sao a mesma metrica e divergem"
            )
        return self


class IndexTrace(BaseModel):
    collection: str | None = None
    points: int | None = None
    corpus_fingerprint: str | None = None
    embedding: str | None = None


class ExpansionTrace(BaseModel):
    rules: list[str] | None = None
    variants: int | None = None


class RetrievalTrace(BaseModel):
    pool_dense: int | None = None
    pool_fts: int | None = None
    fused: int | None = None
    after_cap: int | None = None
    top_k: int | None = None
    pool: dict[str, list[str]] | None = None
    pool_profile: str | None = None


class ContextTrace(BaseModel):
    devices: int | None = None
    tokens: int | None = None
    truncated: bool | None = None


class LatencyTrace(BaseModel):
    expand: float | None = None
    embed: float | None = None
    search: float | None = None
    fuse: float | None = None
    generate: float | None = None
    verify: float | None = None


class Trace(BaseModel):
    """Optional run metadata produced by the pipeline (DEP-2).

    extra="allow" lets the producer add a field without breaking the reader;
    what is typed above fails loudly when the shape is wrong.
    """

    model_config = ConfigDict(extra="allow")

    index: IndexTrace | None = None
    expansion: ExpansionTrace | None = None
    retrieval: RetrievalTrace | None = None
    context: ContextTrace | None = None
    latency_ms: LatencyTrace | None = None
    prompt_version: str | None = None
    model: str | None = None


class GenerationRecord(BaseModel):
    answer: str | None = None
    citacoes: list[str] = Field(default_factory=list)
    claims: int = 0
    claims_supported: list[bool] = Field(default_factory=list)
    abstencao: bool = False
    emergencia: bool = False


class JudgeRecord(BaseModel):
    """Phase F2 judge output; None everywhere until the judge exists."""

    answer_correctness: float | None = None
    answer_relevance: float | None = None
    faithfulness_nli: float | None = None
    semantic_similarity: float | None = None


class QuestionRecord(BaseModel):
    """One question of one run (Anexo A of the plan)."""

    model_config = ConfigDict(populate_by_name=True)

    # The JSON key is "schema" (contract v1).  A field named "schema" shadows
    # BaseModel.schema and makes pydantic warn on every import, so the value is
    # stored as schema_version and read/serialized through the alias; the
    # public attribute record.schema stays available through the property below.
    schema_version: Literal["eval/question/v1"] = Field(
        default=SCHEMA_VERSION, alias="schema", serialization_alias="schema"
    )
    run_id: str
    qid: str
    categoria: str
    dificuldade: str
    split: str
    gold: list[str]
    espera_abstencao: bool
    espera_emergencia: bool
    respondivel: bool
    retrieved: list[str]
    gold_ranks: dict[str, int | None]
    metricas: RecordMetrics | None = None
    latency_ms: MeasuredFloat
    geracao: GenerationRecord
    trace: Trace | None = None
    judge: JudgeRecord | None = None

    @property
    def schema(self) -> Literal["eval/question/v1"]:  # type: ignore[override]
        """The contract key "schema" (stored as schema_version).

        The override is deliberate: BaseModel.schema is the deprecated class
        method that emitted the shadow warning, and the record contract exposes
        the schema version as an attribute.
        """

        return self.schema_version

    @model_validator(mode="after")
    def _metricas_match_respondivel(self) -> QuestionRecord:
        """respondivel and metricas must agree, or n_efetivo lies.

        A hand-edited or legacy file with respondivel=true and metricas=null
        would inflate the effective n of every diagnostic rule while the means
        silently skip the row, so it is refused at the boundary.
        """

        if self.respondivel and self.metricas is None:
            raise ValueError(f"qid {self.qid}: respondivel=true exige metricas não nulas")
        if not self.respondivel and self.metricas is not None:
            raise ValueError(f"qid {self.qid}: respondivel=false exige metricas nulas")
        return self


def gold_ranks(retrieved: Sequence[str], gold: Collection[str]) -> dict[str, int | None]:
    """Rank (1-based) of the first occurrence of each gold id; None if absent.

    Never 0: zero is not a rank and would silently read as "retrieved at the
    top" in any comparison using truthiness.
    """

    ranks: dict[str, int | None] = {item: None for item in gold}
    for position, device_id in enumerate(retrieved, start=1):
        if device_id in ranks and ranks[device_id] is None:
            ranks[device_id] = position
    return ranks


class RecordFileError(ValueError):
    """Invalid record file; the message always carries path:line: motivo."""


def to_json_line(record: QuestionRecord) -> str:
    """One physical line, UTF-8, without ASCII escaping (T7).

    allow_nan=False is deliberate: a NaN that reached this point would produce
    a file no JSON consumer (and no diagnose run) could read back honestly.

    The two E2.3 metrics carry Field(exclude=True) so model_dump keeps the
    eight-key harness projection; this writer owns the record contract and
    adds both names (null when not measured) to every answerable line.
    """

    payload = record.model_dump(mode="json", by_alias=True)
    metricas = record.metricas
    if metricas is not None and isinstance(payload.get("metricas"), dict):
        payload["metricas"]["citation_groundedness"] = metricas.citation_groundedness
        payload["metricas"]["gold_citation_share"] = metricas.gold_citation_share
    return json.dumps(payload, ensure_ascii=False, allow_nan=False)


def write_records(path: str | Path, records: Sequence[QuestionRecord]) -> int:
    """Write the records as JSONL and return the number of lines written."""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="\n") as handle:
        for record in records:
            handle.write(to_json_line(record))
            handle.write("\n")
    return len(records)


def parse_record(payload: Mapping[str, Any], *, where: str = "<registro>") -> QuestionRecord:
    """Validate one decoded record, refusing any other schema contract.

    A file from another contract read as v1 would produce conclusions that are
    silently wrong, so the schema check comes before validation.
    """

    schema = payload.get("schema")
    if schema != SCHEMA_VERSION:
        raise RecordFileError(
            f"{where}: schema desconhecido {schema!r}; esperado {SCHEMA_VERSION!r}"
        )
    try:
        return QuestionRecord.model_validate(dict(payload))
    except ValidationError as exc:
        raise RecordFileError(f"{where}: registro inválido: {exc}") from exc


def read_records(path: str | Path) -> list[QuestionRecord]:
    """Read a JSONL record file, raising RecordFileError with path:line."""

    source = Path(path)
    records: list[QuestionRecord] = []
    with source.open("r", encoding="utf-8") as handle:
        for number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                raise RecordFileError(f"{source}:{number}: JSON inválido: {exc.msg}") from exc
            if not isinstance(payload, dict):
                raise RecordFileError(f"{source}:{number}: esperado um objeto JSON com o registro")
            records.append(parse_record(payload, where=f"{source}:{number}"))
    return records
