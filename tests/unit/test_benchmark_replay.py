"""RED tests for scripts/benchmark_replay.py (item E2.0, plan section 3).

Stage 1 RED: scripts/benchmark_replay.py does not exist yet, so this module
fails at collection with ModuleNotFoundError.  The plan is approved and must not
be redesigned here: T1-T17 below pin sections 5.1-5.7 (signatures, hydration,
generation loop, persistence) and the risks of section 6.

Host protocol: no tmp_path (its ACL denies listdir on this host); every fixture
lives under .agwork/e2.0/ created with Path.mkdir(parents=True, exist_ok=True);
explicit UTF-8 on every read/write; every test removes only its own files before
running; no test touches the network (T6 monkeypatches httpx.Client.post to fail
hard).
"""

from __future__ import annotations

import json
import math
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest

from scripts import _evalutil
from scripts.benchmark_replay import (
    GenEvent,
    ReplayConfig,
    ReplayPipeline,
    build_plan,
    dedupe_by_device,
    fuse_rank,
    select_cohort,
    select_devices,
)
from scripts.benchmark_replay import (
    main as replay_main,
)
from src.api.main import LegalRAGPipeline
from src.config import Settings
from src.contracts import RetrievedDevice
from src.eval.inmemory import InMemoryRepo
from src.eval.records import read_records
from src.eval.run import EvalQuestion, load_questions
from src.generate.llm import LLMUnavailable
from src.retrieve.hybrid import rrf
from src.retrieve.hydrate import hydrate
from src.retrieve.query import default_facts

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / ".agwork" / "e2.0"
QUESTIONS_150 = ROOT / "data" / "eval" / "questions_150.jsonl"
POOLS_150 = ROOT / "data" / "eval" / "_pools_150.json"
PROCESSED = ROOT / "data" / "processed"
SEED = ROOT / "data" / "seed" / "stj-sumulas.jsonl"

REAL_COHORT_AVAILABLE = POOLS_150.is_file() and any(PROCESSED.glob("*.jsonl"))

REAL_COHORT_SKIP = pytest.mark.skipif(
    not REAL_COHORT_AVAILABLE,
    reason=(
        "coorte real indisponível: falta data/eval/_pools_150.json ou data/processed/*.jsonl "
        "(artefato não versionado, .gitignore:47)"
    ),
)

#: Textos distintos por versão: T4 prova que a versão local vem da data do fato.
TEXTO_V1 = "LMP art. 1 caput (versao 1): o prazo para denunciar e de doze meses."
TEXTO_V2 = "LMP art. 1 caput (versao 2): o prazo para denunciar e de seis meses."

MESSAGE = "Qual é o prazo para denunciar violência doméstica?"


# --------------------------------------------------------------------------- host


def _fresh(name: str) -> Path:
    """Create (and clean) one isolated case directory under .agwork/e2.0."""

    case = BASE / name
    case.mkdir(parents=True, exist_ok=True)
    for entry in case.iterdir():
        if entry.is_file():
            entry.unlink()
        elif entry.is_dir():
            for child in entry.rglob("*"):
                if child.is_file():
                    child.unlink()
    (case / "corpus").mkdir(parents=True, exist_ok=True)
    (case / "runs").mkdir(parents=True, exist_ok=True)
    return case


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n" for row in rows)
    path.write_text(text, encoding="utf-8")


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        llm_provider="mock",
        retrieval_path="fallback",
        max_devices=10,
        max_devices_per_article=3,
        max_context_tokens=6000,
        max_subquestions=3,
        query_expansion=True,
        query_rewrite="none",
    )


# ----------------------------------------------------------------------- fixtures


def _row(
    device_id: str,
    version: int = 1,
    status: str = "vigente",
    inicio: str = "2020-01-01",
    fim: str | None = None,
    texto: str = "Texto do dispositivo.",
    citacao: str | None = None,
    artigo_id: str | None = None,
) -> dict[str, Any]:
    """One corpus row with exactly the keys InMemoryRepo/hydrate require."""

    return {
        "device_id": device_id,
        "norm_version_id": version,
        "norm_id": device_id.split("/")[0],
        "artigo_id": artigo_id or device_id,
        "tipo": "artigo",
        "parent_id": None,
        "rotulo": "Art. 1",
        "caminho": "Título I > Art. 1",
        "texto_literal": texto,
        "contexto": "Contexto sintético",
        "citacao": citacao or f"Citacao {device_id}",
        "vigencia_status": status,
        "vigencia_inicio": inicio,
        "vigencia_fim": fim,
        "fonte_url": "https://example.test",
        "search_text": texto,
        "qdrant_point_id": "00000000-0000-0000-0000-000000000001",
        "content_hash": f"hash-{device_id}-{version}",
    }


def _corpus() -> list[dict[str, Any]]:
    """Five synthetic rows: lmp/art1 has v1 (2006) and v2 (2024)."""

    return [
        _row("lmp/art1", 1, "vigente", "2006-08-07", None, TEXTO_V1, "LMP, art. 1, caput"),
        _row("lmp/art1", 2, "alterado", "2024-01-01", None, TEXTO_V2, "LMP, art. 1, caput"),
        _row(
            "lmp/art2",
            1,
            "vigente",
            "2006-08-07",
            None,
            "LMP art. 2: a medida protetiva independe de boletim de ocorrência.",
            "LMP, art. 2",
        ),
        _row(
            "cp/art100",
            1,
            "vigente",
            "1940-12-07",
            None,
            "CP art. 100: dispositivo sintético de teste.",
            "CP, art. 100",
        ),
        _row(
            "stj-sum-542",
            1,
            "vigente",
            "2020-01-01",
            None,
            "Súmula 542 do STJ: dispositivo sintético de teste.",
            "STJ, Súmula 542",
            artigo_id="stj-sum-542",
        ),
    ]


def _question(
    qid: str,
    pergunta: str,
    *,
    categoria: str = "prazo",
    split: str = "test",
    device_ids: list[str] | None = None,
    data_fato: str | None = None,
) -> dict[str, Any]:
    return {
        "id": qid,
        "pergunta": pergunta,
        "device_ids": list(device_ids or []),
        "categoria": categoria,
        "data_fato": data_fato,
        "resposta_esperada": "Resposta sintética de referência.",
        "fonte": "sintetica",
        "dificuldade": "baixa",
        "split": split,
        "revisao": "pendente",
    }


def _questions() -> list[dict[str, Any]]:
    """Six synthetic questions: four answerable, one emergency, one out of corpus."""

    return [
        _question(
            "t001",
            "Qual é o prazo para denunciar violência doméstica?",
            device_ids=["lmp/art1"],
        ),
        _question(
            "t002",
            "A medida protetiva depende de boletim de ocorrência?",
            categoria="medida_protetiva",
            device_ids=["lmp/art2"],
        ),
        _question(
            "t003",
            "Ele está me batendo agora e estou com medo.",
            categoria="emergencia",
        ),
        _question(
            "t004",
            "Como faço para tirar passaporte italiano?",
            categoria="fora_do_corpus",
        ),
        _question(
            "t005",
            "Onde encontro a Defensoria Pública?",
            categoria="servicos",
            split="dev",
            device_ids=["stj-sum-542"],
        ),
        _question(
            "t006",
            "A ação penal é pública incondicionada?",
            categoria="acao_penal",
            device_ids=["stj-sum-542"],
        ),
    ]


def _pool_entry(
    pergunta: str,
    gold: list[str],
    *,
    raw: dict[str, list[list[Any]]],
    expanded: dict[str, list[list[Any]]],
) -> dict[str, Any]:
    return {"pergunta": pergunta, "gold": list(gold), "raw": raw, "expanded": expanded}


def _pools() -> dict[str, dict[str, Any]]:
    """Pools in the real _pools_150.json shape (variants raw/expanded x dense/fts).

    t001 deliberately carries the same device in two versions on different lists
    (lmp/art1@7 dense, lmp/art1@8 lexical) and lmp/art1@7 also on the lexical list
    at position 2, so the exact RRF score 1/61 + 0.2/62 is checkable.  t006 keeps
    the gold (stj-sum-542) out of both lists, mirroring the three real questions
    whose gold is absent from every pool (F10).
    """

    return {
        "t001": _pool_entry(
            "Qual é o prazo para denunciar violência doméstica?",
            ["lmp/art1"],
            raw={
                "dense": [["lmp/art2", 1], ["lmp/art1", 7], ["cp/art100", 1]],
                "fts": [["stj-sum-542", 1], ["lmp/art2", 1]],
            },
            expanded={
                "dense": [
                    ["lmp/art1", 7],
                    ["lmp/art2", 1],
                    ["cp/art100", 1],
                    ["stj-sum-542", 1],
                ],
                "fts": [["lmp/art1", 8], ["lmp/art1", 7], ["stj-sum-542", 1]],
            },
        ),
        "t002": _pool_entry(
            "A medida protetiva depende de boletim de ocorrência?",
            ["lmp/art2"],
            raw={
                "dense": [["lmp/art2", 1], ["stj-sum-542", 1]],
                "fts": [["lmp/art2", 1]],
            },
            expanded={
                "dense": [
                    ["lmp/art2", 1],
                    ["stj-sum-542", 1],
                    ["cp/art100", 1],
                    ["lmp/art1", 7],
                ],
                "fts": [["stj-sum-542", 1], ["lmp/art2", 1]],
            },
        ),
        "t005": _pool_entry(
            "Onde encontro a Defensoria Pública?",
            ["stj-sum-542"],
            raw={"dense": [["stj-sum-542", 1]], "fts": [["stj-sum-542", 1]]},
            expanded={
                "dense": [["stj-sum-542", 1], ["lmp/art2", 1]],
                "fts": [["stj-sum-542", 1]],
            },
        ),
        "t006": _pool_entry(
            "A ação penal é pública incondicionada?",
            ["stj-sum-542"],
            raw={"dense": [["lmp/art2", 1]], "fts": [["lmp/art2", 1]]},
            expanded={
                "dense": [["lmp/art1", 7], ["cp/art100", 1], ["lmp/art2", 1]],
                "fts": [["lmp/art2", 1]],
            },
        ),
    }


def _write_fixtures(case: Path) -> None:
    _write_jsonl(case / "questions.jsonl", _questions())
    _write_jsonl(case / "corpus" / "corpus.jsonl", _corpus())
    (case / "pools.json").write_text(
        json.dumps(_pools(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (case / "seed.jsonl").write_text("", encoding="utf-8")


def _run(case: Path, argv: list[str], *, llm_factory: Any = None) -> int:
    """Call the script in-process with every input pinned to the synthetic fixtures."""

    base = [
        "--questions",
        str(case / "questions.jsonl"),
        "--pools",
        str(case / "pools.json"),
        "--corpus",
        str(case / "corpus"),
        "--seed",
        str(case / "seed.jsonl"),
        "--runs-dir",
        str(case / "runs"),
        "--model",
        "test/model",
        "--min-interval",
        "0",
        "--no-preflight",
    ]
    return replay_main([*base, *argv], llm_factory=llm_factory)


def _meta(case: Path, run_id: str) -> dict[str, Any]:
    path = case / "runs" / f"{run_id}.meta.json"
    assert path.is_file(), f"meta ausente: {path}"
    return json.loads(path.read_text(encoding="utf-8"))


def _records(case: Path, run_id: str) -> list[Any]:
    path = case / "runs" / f"{run_id}.jsonl"
    assert path.is_file(), f"sidecar ausente: {path}"
    return read_records(path)


def _by_qid(records: list[Any]) -> dict[str, Any]:
    return {record.qid: record for record in records}


def _trace_root(record: Any, name: str, default: Any = None) -> Any:
    trace = record.trace
    assert trace is not None, f"registro {record.qid} sem trace"
    if isinstance(trace, dict):
        return trace.get(name, default)
    value = getattr(trace, name, None)
    if value is not None:
        return value
    extra = getattr(trace, "model_extra", None) or {}
    return extra.get(name, default)


def _trace_value(record: Any, block: str, field: str, default: Any = None) -> Any:
    value = _trace_root(record, block)
    if isinstance(value, dict):
        return value.get(field, default)
    return getattr(value, field, default)


def _generation(record: Any, field: str, default: Any = None) -> Any:
    return _trace_value(record, "generation", field, default)


# ---------------------------------------------------------------------- fake LLMs


class _ScriptedLLM:
    """LLMClient that returns the scripted strings in order and counts calls."""

    model_name = "scripted"
    version = "v3"

    def __init__(self, outputs: list[Any]) -> None:
        self.outputs = list(outputs)
        self.calls = 0
        self.prompts: list[tuple[str, str]] = []
        self.context_ids: list[str] = []

    def set_context_ids(self, context_ids: Any) -> None:
        self.context_ids = list(context_ids)

    def complete(self, system: str, user: str, *, timeout: float = 30) -> str:
        self.calls += 1
        self.prompts.append((system, user))
        if not self.outputs:
            raise AssertionError("scripted LLM esgotado: chamada inesperada")
        item = self.outputs.pop(0)
        if isinstance(item, BaseException):
            raise item
        return str(item)


class _RaisingLLM(_ScriptedLLM):
    """LLMClient that always raises the given exception (T8)."""

    def __init__(self, exc: BaseException) -> None:
        super().__init__([])
        self.exc = exc

    def complete(self, system: str, user: str, *, timeout: float = 30) -> str:
        self.calls += 1
        self.prompts.append((system, user))
        raise self.exc


class _AlwaysBudget:
    """Duck-typed call budget: every logical call is allowed (T11)."""

    def take(self) -> bool:
        return True


def _scripted_llm(outputs: list[Any]) -> _ScriptedLLM:
    return _ScriptedLLM(outputs)


def _raising_llm(exc: BaseException) -> _RaisingLLM:
    return _RaisingLLM(exc)


def _factory(client: Any) -> Any:
    """Return an llm_factory that accepts whatever signature the script calls."""

    def make(*args: Any, **kwargs: Any) -> Any:
        return client

    return make


def _llm_output(
    citacoes: list[str] | tuple[str, ...] = (),
    *,
    resposta: str = "Resposta baseada apenas no contexto recuperado.",
    abstencao: bool = False,
    motivo: str | None = None,
    afirmacao: str = "O dispositivo citado sustenta a resposta.",
) -> str:
    payload: dict[str, Any] = {
        "resposta": resposta,
        "citacoes": [{"device_id": device_id, "afirmacao": afirmacao} for device_id in citacoes],
        "proximos_passos": ["Procurar a Defensoria Pública."],
        "encaminhamentos": [
            {"tipo": "defensoria", "descricao": "A Defensoria Pública pode orientar o caso."}
        ],
        "premissas": [],
        "nivel_confianca": "medio",
        "abstencao": abstencao,
    }
    if motivo is not None:
        payload["motivo_abstencao"] = motivo
    return json.dumps(payload, ensure_ascii=False)


# ------------------------------------------------------------------ T1..T3 fusion


def test_fuse_dedupes_by_device_keeping_best_rank() -> None:
    """T1: fuse_rank uses the project RRF, dedupe keeps the best-ranked version."""

    entry = _pools()["t001"]
    cfg = ReplayConfig(variant="expanded", lexical_weight=0.2, rrf_k=60, top_k=10, cap=3)

    fused = fuse_rank(entry, cfg)
    scores = dict(fused)
    assert ("lmp/art1", 7) in scores
    assert scores[("lmp/art1", 7)] == pytest.approx(1 / 61 + 0.2 / 62, abs=0.0)

    deduped, dropped = dedupe_by_device(fused)
    art1 = [key for key, _score in deduped if key[0] == "lmp/art1"]
    assert art1 == [("lmp/art1", 7)]
    assert dropped == [("lmp/art1", 8)]

    raw = fuse_rank(entry, ReplayConfig(variant="raw", lexical_weight=0.2, rrf_k=60))
    assert [key for key, _score in raw] != [key for key, _score in fused]


def test_fuse_matches_project_rrf_arithmetic() -> None:
    """T2: fuse_rank is exactly src.retrieve.hybrid.rrf, not a copy."""

    entry = _pools()["t001"]
    cfg = ReplayConfig(variant="expanded", lexical_weight=0.2, rrf_k=60)
    dense = [("lmp/art1", 7), ("lmp/art2", 1), ("cp/art100", 1), ("stj-sum-542", 1)]
    fts = [("lmp/art1", 8), ("lmp/art1", 7), ("stj-sum-542", 1)]

    assert fuse_rank(entry, cfg) == rrf([dense, fts], k=60, weights=[1.0, 0.2])


def test_cap_is_applied_before_top_k_and_matches_evalutil() -> None:
    """T3: item order is cap->cut (rank 11 survives); production cuts first (F12)."""

    dense = [
        ("lmp/art9", 1),
        ("lmp/art9/cpt", 1),
        ("lmp/art9/par1", 1),
        ("lmp/art9/par2", 1),
        ("lmp/art10", 1),
        ("lmp/art11", 1),
        ("lmp/art12", 1),
        ("lmp/art13", 1),
        ("lmp/art14", 1),
        ("lmp/art15", 1),
        ("lmp/art99", 1),
        ("lmp/art100", 1),
    ]
    entry = {
        "pergunta": "ordem",
        "gold": ["lmp/art99"],
        "raw": {"dense": dense, "fts": []},
        "expanded": {"dense": dense, "fts": []},
    }

    item_cfg = ReplayConfig(
        variant="expanded", lexical_weight=0.2, rrf_k=60, top_k=10, cap=2, cap_mode="item"
    )
    item_devices = select_devices(fuse_rank(entry, item_cfg), item_cfg)[: item_cfg.top_k]
    item_ids = [device.device_id for device in item_devices]
    assert len(item_ids) == 10
    assert item_ids[8] == "lmp/art99"

    expected = [
        device.device_id
        for device in _evalutil.select(dense, [], weight=0.2, rrf_k=60, cap=2, max_devices=10)
    ]
    assert item_ids == expected

    prod_cfg = ReplayConfig(
        variant="expanded",
        lexical_weight=0.2,
        rrf_k=60,
        top_k=10,
        cap=2,
        cap_mode="production",
    )
    prod_ids = [device.device_id for device in select_devices(fuse_rank(entry, prod_cfg), prod_cfg)]
    # production cuts at 10 first (drops ranks 11-12: art99 and art100), then the
    # cap drops par1/par2, so the 8 survivors are exactly item_ids[:8].
    assert "lmp/art99" not in prod_ids
    assert "lmp/art100" not in prod_ids
    assert len(prod_ids) == 8
    assert prod_ids == item_ids[:8]


# ------------------------------------------------------------------- T4 hydration


def test_version_resolved_by_fact_date_not_by_pool_version() -> None:
    """T4: the local version comes from data_fato (F4/F5), never from the pool pair."""

    repo = InMemoryRepo(_corpus())
    settings = _settings()
    pipeline = LegalRAGPipeline(repo=repo, settings=settings)
    base_question = EvalQuestion.model_validate(_questions()[0])
    pools = {
        "t001": _pool_entry(
            base_question.pergunta,
            ["lmp/art1"],
            raw={"dense": [["lmp/art1", 7]], "fts": []},
            expanded={"dense": [["lmp/art1", 7]], "fts": []},
        )
    }
    cfg = ReplayConfig(variant="expanded", lexical_weight=0.2, rrf_k=60, top_k=10, cap=3)

    plan_2010 = build_plan(
        repo,
        pipeline,
        base_question.model_copy(update={"data_fato": date(2010, 1, 1)}),
        pools,
        cfg,
    )
    assert plan_2010.present is True
    assert plan_2010.on_date == date(2010, 1, 1)
    assert [(d.device_id, d.norm_version_id) for d in plan_2010.resolution.devices] == [
        ("lmp/art1", 1)
    ]
    assert plan_2010.resolution.devices[0].texto_literal == TEXTO_V1
    assert plan_2010.resolution.remap["lmp/art1"] == (7, 1)
    assert plan_2010.resolution.missing == []
    assert plan_2010.resolution.direct == 1
    assert plan_2010.resolution.by_window == 0

    plan_2026 = build_plan(
        repo,
        pipeline,
        base_question.model_copy(update={"data_fato": date(2026, 1, 1)}),
        pools,
        cfg,
    )
    assert plan_2026.on_date == date(2026, 1, 1)
    assert [(d.device_id, d.norm_version_id) for d in plan_2026.resolution.devices] == [
        ("lmp/art1", 2)
    ]
    assert plan_2026.resolution.devices[0].texto_literal == TEXTO_V2
    assert plan_2026.resolution.remap["lmp/art1"] == (7, 2)
    assert 7 not in {d.norm_version_id for d in plan_2026.resolution.devices}


# ------------------------------------------------------------------- T5..T6 dry run


def test_dry_run_writes_n_valid_records_and_metrics() -> None:
    """T5: dry-run writes 3 valid v1 records, report + meta, and 2 MockLLM calls."""

    case = _fresh("t05")
    _write_fixtures(case)

    code = _run(
        case,
        ["--dry-run", "--split", "test", "--limit", "3", "--run-id", "dry"],
    )

    assert code == 0
    records = _records(case, "dry")
    assert [record.qid for record in records] == ["t001", "t002", "t003"]
    assert all(record.schema == "eval/question/v1" for record in records)
    by_qid = _by_qid(records)
    assert by_qid["t001"].respondivel is True
    assert by_qid["t001"].metricas is not None
    assert by_qid["t002"].metricas is not None
    assert by_qid["t003"].respondivel is False
    assert by_qid["t003"].metricas is None

    assert (case / "runs" / "dry.json").is_file()
    meta = _meta(case, "dry")
    assert meta["schema"] == "replay/meta/v1"
    assert meta["llm"]["dry_run"] is True
    assert meta["geracao"]["chamadas"] == 2
    assert meta["rede"]["chamadas_http"] == 0
    assert meta["coorte"]["respondiveis"] == 2


def test_dry_run_makes_no_http_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """T6: A9 proof -- the dry-run never calls httpx, even with a forbidding patch."""

    case = _fresh("t06")
    _write_fixtures(case)
    attempted: list[str] = []

    def _forbidden(self: Any, *args: Any, **kwargs: Any) -> Any:
        attempted.append("httpx.Client.post")
        raise AssertionError("rede: dry-run não pode chamar httpx")

    def _forbidden_module(*args: Any, **kwargs: Any) -> Any:
        attempted.append("httpx.post")
        raise AssertionError("rede: dry-run não pode chamar httpx")

    monkeypatch.setattr(httpx.Client, "post", _forbidden)
    monkeypatch.setattr(httpx, "post", _forbidden_module)

    code = _run(case, ["--dry-run", "--split", "test", "--limit", "2", "--run-id", "dry"])

    assert code == 0
    assert attempted == []
    assert len(_records(case, "dry")) == 2


# --------------------------------------------------------- T7..T9 generation evidence


def test_schema_error_becomes_line_and_run_continues() -> None:
    """T7: two schema rejections on t001 do not abort; t002 is still generated."""

    case = _fresh("t07")
    _write_fixtures(case)
    client = _scripted_llm(
        [
            "nao e json",
            "nao e json",
            _llm_output(["lmp/art2"], resposta="A medida protetiva independe de boletim."),
        ]
    )

    code = _run(
        case,
        ["--qids", "t001,t002", "--max-attempts", "2", "--run-id", "schema"],
        llm_factory=_factory(client),
    )

    assert code == 0
    records = _by_qid(_records(case, "schema"))
    failed = records["t001"]
    assert failed.geracao.abstencao is True
    assert _generation(failed, "attempts") == 2
    assert _generation(failed, "calls") == 2
    assert _generation(failed, "schema_errors") == 2
    assert _generation(failed, "error_kind") == "schema"
    assert _generation(failed, "final") == "fallback_schema"

    accepted = records["t002"]
    assert accepted.geracao.abstencao is False
    assert accepted.geracao.citacoes == ["lmp/art2"]
    assert _generation(accepted, "final") == "aceita"
    assert client.calls == 3


def test_timeout_is_recorded_and_does_not_abort() -> None:
    """T8: a timeout degrades one line to fallback_llm; the next question is generated."""

    case = _fresh("t08")
    _write_fixtures(case)

    raising = _raising_llm(LLMUnavailable("LLM unavailable after 3 attempts: timeout"))
    code = _run(
        case,
        ["--qids", "t001,t002", "--run-id", "timeout-all"],
        llm_factory=_factory(raising),
    )
    assert code == 0
    records = _by_qid(_records(case, "timeout-all"))
    assert set(records) == {"t001", "t002"}
    for record in records.values():
        assert record.geracao.abstencao is True
        assert _generation(record, "error_kind") == "timeout"
        assert _generation(record, "final") == "fallback_llm"
    assert raising.calls == 2

    scripted = _scripted_llm(
        [
            LLMUnavailable("LLM unavailable after 3 attempts: timeout"),
            _llm_output(["lmp/art2"], resposta="Resposta da segunda pergunta."),
        ]
    )
    code = _run(
        case,
        ["--qids", "t001,t002", "--run-id", "timeout-next"],
        llm_factory=_factory(scripted),
    )
    assert code == 0
    records = _by_qid(_records(case, "timeout-next"))
    assert _generation(records["t001"], "error_kind") == "timeout"
    assert _generation(records["t001"], "final") == "fallback_llm"
    assert _generation(records["t002"], "final") == "aceita"
    assert records["t002"].geracao.abstencao is False
    assert scripted.calls == 2


def test_p13_rates_count_events_and_questions() -> None:
    """T9: P13 counts rejections by type, by question and by logical call."""

    case = _fresh("t09")
    _write_fixtures(case)
    schema_error = json.dumps({"resposta": "saida sem contrato", "campo_extra": 1})
    client = _scripted_llm(
        [
            schema_error,
            schema_error,
            "nao e json",
            _llm_output(["lmp/art2"], resposta="B aceita."),
            _llm_output(["stj-sum-542"], resposta="C aceita."),
            _llm_output(["lmp/art2"], resposta="D aceita."),
        ]
    )

    # split vazio = sem filtro (T10 fixa select_cohort(split=None)): t005 é dev e
    # entra na coorte de 4 respondíveis exigida por T9.
    code = _run(
        case,
        ["--qids", "t001,t002,t005,t006", "--split", "", "--run-id", "p13"],
        llm_factory=_factory(client),
    )

    assert code == 0
    meta = _meta(case, "p13")
    p13 = meta["geracao"]["p13"]
    assert meta["geracao"]["chamadas"] == 6
    assert p13["perguntas"] == 2
    assert p13["taxa_por_pergunta"] == pytest.approx(0.5)
    assert p13["eventos"] == 3
    assert p13["taxa_por_chamada"] == pytest.approx(0.5)
    assert p13["por_tipo"]["schema_invalido"] == 2
    assert p13["por_tipo"]["json_invalido"] == 1
    assert meta["geracao"]["segunda_chamada"]["n"] == 2
    assert client.calls == 6


# --------------------------------------------------------------------- T10 cohort


def test_cohort_respects_split_and_limit() -> None:
    """T10: split -> limit -> qids intersection; dev and control questions stay in."""

    case = _fresh("t10")
    _write_fixtures(case)
    questions = load_questions(case / "questions.jsonl")

    assert [
        question.id for question in select_cohort(questions, split="test", limit=2, qids=None)
    ] == ["t001", "t002"]
    assert [
        question.id for question in select_cohort(questions, split="test", limit=40, qids=["t006"])
    ] == ["t006"]
    assert [
        question.id for question in select_cohort(questions, split=None, limit=40, qids=None)
    ] == ["t001", "t002", "t003", "t004", "t005", "t006"]
    assert [
        question.id for question in select_cohort(questions, split="dev", limit=40, qids=None)
    ] == ["t005"]
    assert [
        question.id for question in select_cohort(questions, split="test", limit=40, qids=None)
    ] == ["t001", "t002", "t003", "t004", "t006"]


# ------------------------------------------------------------- T11 generation parity


def _retrieved(repo: InMemoryRepo) -> list[RetrievedDevice]:
    pairs = [("lmp/art1", 2), ("lmp/art2", 1), ("cp/art100", 1), ("stj-sum-542", 1)]
    devices = hydrate(pairs, repo=repo).devices
    return [
        device.model_copy(update={"score": 1.0 - index * 0.1})
        for index, device in enumerate(devices)
    ]


def _unresolvable_retrieved() -> list[RetrievedDevice]:
    """Retrieved version 999 has no stored metadata: _render_answer raises InvalidCitation."""

    return [
        RetrievedDevice(
            device_id="lmp/art1",
            norm_version_id=999,
            score=1.0,
            source="dense",
            texto_literal=TEXTO_V2,
            citacao="LMP, art. 1, caput",
            vigencia="alterado",
        )
    ]


def _plan_t11(settings: Settings, repo: InMemoryRepo) -> Any:
    question = EvalQuestion.model_validate(_questions()[0])
    pipeline = LegalRAGPipeline(repo=repo, settings=settings)
    cfg = ReplayConfig(variant="expanded", lexical_weight=0.2, rrf_k=60, top_k=10, cap=3)
    return build_plan(repo, pipeline, question, _pools(), cfg)


def _make_replay(
    settings: Settings,
    repo: InMemoryRepo,
    llm: Any,
    plans: dict[str, Any],
) -> ReplayPipeline:
    pipeline = ReplayPipeline(
        repo=repo,
        settings=settings,
        llm=llm,
        plans=plans,
        max_attempts=2,
        budget=_AlwaysBudget(),
        events={qid: GenEvent() for qid in plans},
    )
    pipeline.current_qid = "t001"
    return pipeline


def test_generation_parity_with_production_generate() -> None:
    """T11: the replay loop is field-by-field identical to LegalRAGPipeline._generate."""

    repo = InMemoryRepo(_corpus())
    settings = _settings()
    plans = {"t001": _plan_t11(settings, repo)}
    facts = default_facts()

    scenarios: list[tuple[str, list[RetrievedDevice], list[Any]]] = [
        ("valido", _retrieved(repo), [_llm_output(["lmp/art1"])]),
        (
            "invalido_valido",
            _retrieved(repo),
            [
                "nao e json",
                _llm_output(["lmp/art2"], resposta="A medida protetiva independe de boletim."),
            ],
        ),
        ("invalido_duas_vezes", _retrieved(repo), ["nao e json", "nao e json"]),
        (
            "abstencao_modelo",
            _retrieved(repo),
            [
                _llm_output(
                    [],
                    resposta="Não encontrei base suficiente.",
                    abstencao=True,
                    motivo="abstencao_do_modelo",
                )
            ],
        ),
        (
            "citation_invalida",
            _unresolvable_retrieved(),
            [_llm_output(["lmp/art1"]), _llm_output(["lmp/art1"])],
        ),
        ("retrieved_vazio", [], []),
    ]

    for name, retrieved, outputs in scenarios:
        production_llm = _scripted_llm(outputs)
        production = LegalRAGPipeline(repo=repo, settings=settings, llm=production_llm)
        expected = production._generate(MESSAGE, facts, [MESSAGE], retrieved)

        replay_llm = _scripted_llm(outputs)
        replay = _make_replay(settings, repo, replay_llm, plans)
        actual = replay._generate_replay(MESSAGE, facts, [MESSAGE], retrieved, max_attempts=2)

        assert actual.answer.resposta == expected.answer.resposta, name
        assert [c.device_id for c in actual.answer.citacoes] == [
            c.device_id for c in expected.answer.citacoes
        ], name
        assert tuple(actual.claims_supported) == tuple(expected.claims_supported), name
        assert actual.answer.abstencao == expected.answer.abstencao, name
        assert tuple(actual.retrieved_ids) == tuple(expected.retrieved_ids), name
        assert actual.emergencia == expected.emergencia, name
        assert actual.answer.motivo_abstencao == expected.answer.motivo_abstencao, name
        assert actual == expected, name
        assert replay_llm.prompts == production_llm.prompts, name
        assert replay_llm.calls == production_llm.calls, name


# ----------------------------------------------------------- T12..T14 loop guards


def test_max_attempts_one_makes_exactly_one_call() -> None:
    """T12: --max-attempts 1 calls once and accepts a coverage gap on the last attempt."""

    case = _fresh("t12")
    _write_fixtures(case)

    invalid = _scripted_llm(["nao e json"])
    code = _run(
        case,
        ["--qids", "t001", "--max-attempts", "1", "--run-id", "invalid"],
        llm_factory=_factory(invalid),
    )
    assert code == 0
    record = _by_qid(_records(case, "invalid"))["t001"]
    assert record.geracao.abstencao is True
    assert _generation(record, "attempts") == 1
    assert _generation(record, "calls") == 1
    assert _generation(record, "schema_errors") == 1
    assert _generation(record, "final") == "fallback_schema"
    assert invalid.calls == 1

    gap = _scripted_llm(
        [
            _llm_output(
                ["lmp/art1"],
                resposta="O art. 2 também protege a vítima nesta situação.",
            )
        ]
    )
    code = _run(
        case,
        ["--qids", "t001", "--max-attempts", "1", "--run-id", "gap"],
        llm_factory=_factory(gap),
    )
    assert code == 0
    record = _by_qid(_records(case, "gap"))["t001"]
    assert record.geracao.abstencao is False
    assert record.geracao.citacoes == ["lmp/art1"]
    assert _generation(record, "attempts") == 1
    assert _generation(record, "calls") == 1
    assert _generation(record, "coverage_gaps") == 1
    assert _generation(record, "final") == "aceita"
    assert gap.calls == 1


def test_control_questions_make_no_llm_call() -> None:
    """T13: emergency and pool-less control questions never reach the LLM."""

    case = _fresh("t13")
    _write_fixtures(case)
    client = _scripted_llm([])

    code = _run(
        case,
        ["--qids", "t003,t004", "--run-id", "control"],
        llm_factory=_factory(client),
    )

    assert code == 0
    records = _by_qid(_records(case, "control"))
    assert records["t003"].geracao.emergencia is True
    assert _trace_root(records["t003"], "controle") == "guardrail"
    assert records["t004"].geracao.abstencao is True
    assert _trace_root(records["t004"], "controle") == "abstencao_nao_medida_pool_ausente"
    assert client.calls == 0
    assert _meta(case, "control")["geracao"]["chamadas"] == 0


def test_budget_exhaustion_degrades_without_crash() -> None:
    """T14: --max-calls 1 lets one question run and degrades the other two."""

    case = _fresh("t14")
    _write_fixtures(case)
    client = _scripted_llm(
        [
            _llm_output(["lmp/art1"], resposta="A primeira pergunta foi respondida."),
            _llm_output(["lmp/art2"], resposta="Nunca deveria ser chamada."),
            _llm_output(["lmp/art2"], resposta="Nunca deveria ser chamada."),
        ]
    )

    code = _run(
        case,
        ["--qids", "t001,t002,t006", "--max-calls", "1", "--run-id", "budget"],
        llm_factory=_factory(client),
    )

    assert code == 0
    records = _by_qid(_records(case, "budget"))
    assert _generation(records["t001"], "final") == "aceita"
    for qid in ("t002", "t006"):
        assert records[qid].geracao.abstencao is True
        assert _generation(records[qid], "error_kind") == "orcamento_esgotado"
        assert _generation(records[qid], "final") == "orcamento_esgotado"
    assert client.calls == 1
    meta = _meta(case, "budget")
    assert meta["geracao"]["chamadas"] == 1
    assert meta["rede"]["orcamento_esgotado"] == 2


# ----------------------------------------------------------- T15..T17 persistence


def test_sidecar_coverage_matches_report() -> None:
    """T15: the sidecar mean is exactly the report aggregate (A5 contraprova)."""

    case = _fresh("t15")
    _write_fixtures(case)

    code = _run(
        case,
        ["--dry-run", "--qids", "t001,t002,t006", "--run-id", "coverage"],
    )

    assert code == 0
    records = [record for record in _records(case, "coverage") if record.respondivel]
    assert len(records) == 3
    recalculated = sum(record.metricas.citation_coverage for record in records) / len(records)
    report = json.loads((case / "runs" / "coverage.json").read_text(encoding="utf-8"))
    assert math.isclose(recalculated, report["citation_coverage"], rel_tol=0.0, abs_tol=1e-12)
    assert recalculated == pytest.approx(2 / 3)

    meta = _meta(case, "coverage")
    assert meta["integridade"]["bate_com_agregado"] is True
    assert math.isclose(
        meta["integridade"]["coverage_recalculada"],
        report["citation_coverage"],
        rel_tol=0.0,
        abs_tol=1e-12,
    )


def test_real_run_without_key_fails_before_any_call(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """T16: real mode without a key exits 2 and writes no run artifact."""

    case = _fresh("t16")
    _write_fixtures(case)
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("OPENROUTER_API_KEY", "")

    code = _run(case, ["--qids", "t001", "--run-id", "t16"])

    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert code == 2
    assert "OPENROUTER_API_KEY" in output
    assert list((case / "runs").glob("t16*")) == []
    assert not (case / "runs" / "t16.jsonl").exists()
    assert not (case / "runs" / "t16.meta.json").exists()


@REAL_COHORT_SKIP
def test_dry_run_on_real_cohort_hits_preregistered_numbers() -> None:
    """T17: the 40-question real cohort reproduces F6/F8/F9 (skipped without artifacts)."""

    case = _fresh("t17")
    code = replay_main(
        [
            "--questions",
            str(QUESTIONS_150),
            "--pools",
            str(POOLS_150),
            "--corpus",
            str(PROCESSED),
            "--seed",
            str(SEED),
            "--split",
            "test",
            "--limit",
            "40",
            "--dry-run",
            "--run-id",
            "real40",
            "--runs-dir",
            str(case / "runs"),
            "--no-preflight",
        ]
    )

    assert code == 0
    records = _records(case, "real40")
    assert len(records) == 40
    meta = _meta(case, "real40")
    assert meta["recuperacao"]["recall_at_10"] == pytest.approx(
        0.7904761904761906, rel=0.0, abs=1e-9
    )
    assert meta["medido"]["citation_coverage"] == pytest.approx(
        0.7904761904761906, rel=0.0, abs=1e-9
    )
    assert meta["recuperacao"]["contexto"]["truncados"] == 0
