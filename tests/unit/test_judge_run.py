"""RED tests for scripts/judge_run.py (item G6, plan sections 4.1-4.2).

Stage 1 RED: scripts/judge_run.py does not exist yet, so this module fails at
collection with ModuleNotFoundError.  The plan is approved and must not be
redesigned here: T1-T19 below pin sections 2 (the rubric and the two
contracts), 4.2 (the 19 tests) and 6 (signatures) of .diag/etapa2/G6/plan.md.

Host protocol: no tmp_path (its ACL denies listdir on this host); every fixture
lives under .agwork/g6/ created with Path.mkdir(parents=True, exist_ok=True);
explicit UTF-8 on every read/write; no test touches the network (T5 patches
httpx to fail hard, T18 injects a fake httpx client); no test writes outside
.agwork/g6/.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from pathlib import Path
from typing import Any

import httpx
import pytest

from scripts.diagnose import main as diagnose_main
from scripts.judge_run import (
    CAMPOS_CONTRATO,
    GRADE,
    RUBRIC,
    JudgeConfig,
    JudgeEngine,
    JudgeFormatError,
    JudgeItem,
    ModeloTracker,
    RecordingHTTPClient,
    agreement,
    build_client,
    parse_judge_output,
    render_correcao_prompt,
    render_lastro_prompt,
    render_system_prompt,
    wilson_interval,
)
from scripts.judge_run import main as judge_main
from src.config import Settings
from src.eval.records import JudgeRecord, parse_record
from src.generate.llm import LLMUnavailable, OpenRouterLLM

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / ".agwork" / "g6"
CALIBRATION = ROOT / "data" / "eval" / "judge_calibration.jsonl"

RUN_ID = "run-t"
AS_OF = "2026-11-26"
MARKER = re.compile(r"\b(cal-\d{2}|t\d{3})\b")

#: Texto com "ção": T7 prova que o arquivo julgado é UTF-8, sem escape ASCII.
PROTECAO = "A proteção não exige boletim de ocorrência."
NOVA_LINHA = "\n"
CERCA = chr(96) * 3


# --------------------------------------------------------------------------- host


def _fresh(name: str) -> Path:
    """Create (and clean) one isolated case directory under .agwork/g6."""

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
    text = "".join(
        json.dumps(row, ensure_ascii=False, allow_nan=False) + NOVA_LINHA for row in rows
    )
    path.write_text(text, encoding="utf-8")


def _jsonl(path: Path) -> list[dict[str, Any]]:
    assert path.is_file(), f"arquivo ausente: {path}"
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def _by_qid(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {row["qid"]: row for row in rows}


def _fold(text: str) -> str:
    """Accent- and case-insensitive projection: assertions survive "nao"/"não"."""

    decomposed = unicodedata.normalize("NFKD", str(text))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()


def _num_norm(text: str) -> str:
    """Fold accents and decimal commas: "0,857" and "0.857" read the same."""

    return _fold(text).replace(",", ".")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --------------------------------------------------------------------- fixtures


def _row(
    device_id: str,
    *,
    texto: str = "LMP art. 2: a medida protetiva independe de boletim de ocorrência.",
    citacao: str = "LMP, art. 2",
    version: int = 1,
    status: str = "vigente",
    inicio: str = "2006-08-07",
    fim: str | None = None,
) -> dict[str, Any]:
    return {
        "device_id": device_id,
        "norm_version_id": version,
        "norm_id": device_id.split("/")[0],
        "artigo_id": device_id,
        "tipo": "artigo",
        "parent_id": None,
        "rotulo": "Art. 2",
        "caminho": "Título I > Art. 2",
        "texto_literal": texto,
        "contexto": "Contexto sintético",
        "citacao": citacao,
        "vigencia_status": status,
        "vigencia_inicio": inicio,
        "vigencia_fim": fim,
        "fonte_url": "https://example.test",
        "search_text": texto,
        "qdrant_point_id": "00000000-0000-0000-0000-000000000001",
        "content_hash": f"hash-{device_id}-{version}",
    }


def _corpus() -> list[dict[str, Any]]:
    return [
        _row("lmp/art2"),
        _row(
            "stj-sum-542",
            texto="Súmula 542 do STJ: a ação penal é pública incondicionada.",
            citacao="STJ, Súmula 542",
        ),
    ]


def _metricas(
    coverage: float = 1.0,
    groundedness: float = 1.0,
    citation_groundedness: float = 1.0,
) -> dict[str, Any]:
    """The 8 harness metrics plus the two E2.3 fields, all consistent."""

    return {
        "recall_at_10": 1.0,
        "article_recall_at_10": 1.0,
        "recall_per_question": 1.0,
        "mrr_at_10": 1.0,
        "ndcg_at_10": 1.0,
        "citation_precision": 1.0,
        "citation_coverage": coverage,
        "groundedness": groundedness,
        "citation_groundedness": citation_groundedness,
        "gold_citation_share": coverage,
    }


def _pair(
    qid: str,
    *,
    categoria: str = "prazo",
    dificuldade: str = "baixa",
    respondivel: bool = True,
    abstencao: bool = False,
    final: str = "aceita",
    claims: int = 2,
    answer: str | None = None,
    esperada: str | None = None,
    retrieved: tuple[str, ...] = ("lmp/art2",),
    espera_abstencao: bool = False,
    espera_emergencia: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """One sidecar record (v1, judge=null) and its questions_150 row."""

    resposta = answer if answer is not None else f"{PROTECAO} Resposta sintética de {qid}."
    referencia = (
        esperada
        if esperada is not None
        else f"Referência sintética para {qid}: a medida protetiva não exige boletim de ocorrência."
    )
    # Abstenção não afirma nada: claims==0 é o que o juiz lê para pular a rubrica B.
    effective_claims = 0 if abstencao else claims
    record: dict[str, Any] = {
        "schema": "eval/question/v1",
        "run_id": RUN_ID,
        "qid": qid,
        "categoria": categoria,
        "dificuldade": dificuldade,
        "split": "test",
        "gold": list(retrieved),
        "espera_abstencao": espera_abstencao,
        "espera_emergencia": espera_emergencia,
        "respondivel": respondivel,
        "retrieved": list(retrieved),
        "gold_ranks": {device: index + 1 for index, device in enumerate(retrieved)},
        "metricas": _metricas() if respondivel else None,
        "latency_ms": 12.5,
        "geracao": {
            "answer": resposta,
            "citacoes": [] if abstencao else list(retrieved),
            "claims": effective_claims,
            "claims_supported": [True] * effective_claims,
            "abstencao": abstencao,
            "emergencia": espera_emergencia,
        },
        "trace": {"model": "openrouter/free", "generation": {"final": final}},
        "judge": None,
    }
    question: dict[str, Any] = {
        "id": qid,
        "pergunta": f"{qid}: medida protetiva de urgência depende de boletim de ocorrência?",
        "device_ids": list(retrieved),
        "categoria": categoria,
        "data_fato": "2026-10-01",
        "resposta_esperada": referencia,
        "fonte": "sintetica",
        "dificuldade": dificuldade,
        "split": "test",
    }
    return record, question


def _write_case(
    case: Path,
    pairs: list[tuple[dict[str, Any], dict[str, Any]]],
) -> None:
    _write_jsonl(case / "sidecar.jsonl", [record for record, _ in pairs])
    _write_jsonl(case / "questions.jsonl", [question for _, question in pairs])
    _write_jsonl(case / "corpus" / "corpus.jsonl", _corpus())
    (case / "seed.jsonl").write_text("", encoding="utf-8")


def _six_pairs() -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Six answerable questions: four accept, one falls back, one abstains."""

    return [
        _pair("t001", categoria="prazo"),
        _pair("t002", categoria="medida_protetiva"),
        _pair("t003", categoria="servicos"),
        _pair("t004", categoria="acao_penal"),
        _pair("t005", categoria="prazo", final="fallback_llm", claims=1),
        _pair("t006", categoria="prazo", final="absteve_modelo", abstencao=True),
    ]


# ------------------------------------------------------------------ fake judge


def _body_a(
    *,
    correctness: Any = 1.0,
    relevance: Any = 1.0,
    similarity: Any = 1.0,
    justificativa: str = "o trecho confere com a referência",
) -> dict[str, Any]:
    return {
        "answer_correctness": correctness,
        "answer_relevance": relevance,
        "semantic_similarity": similarity,
        "justificativas": {
            "answer_correctness": justificativa,
            "answer_relevance": justificativa,
            "semantic_similarity": justificativa,
        },
        "trecho_que_sustenta": "trecho literal da resposta",
        "fatos_ausentes_ou_errados": ["detalhe irrelevante"],
    }


def _body_b(
    *,
    faithfulness: Any = 1.0,
    suficiente: Any = True,
    justificativa: str = "o contexto sustenta as afirmações",
) -> dict[str, Any]:
    return {
        "faithfulness_nli": faithfulness,
        "contexto_suficiente": suficiente,
        "justificativas": {"faithfulness_nli": justificativa},
        "afirmacoes_sem_lastro": [],
    }


def _json_a(**kwargs: Any) -> str:
    return json.dumps(_body_a(**kwargs), ensure_ascii=False)


def _json_b(**kwargs: Any) -> str:
    return json.dumps(_body_b(**kwargs), ensure_ascii=False)


class _FakeJudge:
    """Offline LLMClient: answers by rubric and by the qid printed in the prompt.

    script[key] accepts a string (returned every time), a list (consumed in
    order, last item repeats) or an exception (raised).  key is "t002",
    "t002/A", "t002/B" or "cal-01".  Prompts without a cohort qid are the
    calibration cases and use "calibration" (a string or {"A": ..., "B": ...}).
    """

    model_name = "fake"
    version = "g6"

    def __init__(
        self,
        script: dict[str, Any] | None = None,
        *,
        calibration: Any = None,
        default: Any = None,
    ) -> None:
        self.script = dict(script or {})
        self.calibration = calibration
        self.default = default
        self.calls = 0
        self.prompts: list[tuple[str, str]] = []
        self._queues: dict[str, list[Any]] = {}

    def complete(self, system: str, user: str, *, timeout: float = 30) -> str:
        self.calls += 1
        self.prompts.append((system, user))
        rubrica = "B" if "RUBRICA B" in user else "A"
        match = MARKER.search(user)
        qid = match.group(1) if match else None
        if qid is not None:
            for chave in (f"{qid}/{rubrica}", qid):
                if chave in self.script:
                    return self._resolve(self._next(chave))
        if self.calibration is not None and (qid is None or qid.startswith("cal-")):
            return self._resolve(self._pick(self.calibration, rubrica))
        if self.default is not None:
            return self._resolve(self._pick(self.default, rubrica))
        return _json_a() if rubrica == "A" else _json_b()

    def _next(self, chave: str) -> Any:
        valor = self.script[chave]
        if not isinstance(valor, list):
            return valor
        fila = self._queues.setdefault(chave, list(valor))
        if len(fila) > 1:
            return fila.pop(0)
        return fila[0]

    @staticmethod
    def _pick(valor: Any, rubrica: str) -> Any:
        if isinstance(valor, dict) and ("A" in valor or "B" in valor):
            return valor.get(rubrica, valor.get("A"))
        return valor

    @staticmethod
    def _resolve(valor: Any) -> str:
        if isinstance(valor, BaseException):
            raise valor
        return str(valor)


def _factory(client: Any) -> Any:
    """judge_factory with whatever signature the script calls it with."""

    def make(*args: Any, **kwargs: Any) -> Any:
        return client

    return make


# ------------------------------------------------------------------------- run


def _run(
    case: Path,
    argv: list[str] | None = None,
    *,
    judge_factory: Any = None,
    calibration: bool = False,
) -> int:
    """Call scripts.judge_run.main in process with every input pinned."""

    base = [
        "--sidecar",
        str(case / "sidecar.jsonl"),
        "--questions",
        str(case / "questions.jsonl"),
        "--corpus",
        str(case / "corpus"),
        "--seed",
        str(case / "seed.jsonl"),
        "--runs-dir",
        str(case / "runs"),
        "--as-of",
        AS_OF,
        "--min-interval",
        "0",
        "--model",
        "test/judge",
        "--repeat-sample",
        "0",
    ]
    if not calibration:
        base.append("--no-calibration")
    return judge_main([*base, *(argv or [])], judge_factory=judge_factory)


def _meta(case: Path, run_id: str = RUN_ID, *, dry: bool = False) -> dict[str, Any]:
    nome = f"{run_id}.dryrun.judge.meta.json" if dry else f"{run_id}.judge.meta.json"
    caminho = case / "runs" / nome
    assert caminho.is_file(), f"meta ausente: {caminho}"
    return json.loads(caminho.read_text(encoding="utf-8"))


def _judged(case: Path, run_id: str = RUN_ID, *, dry: bool = False) -> list[dict[str, Any]]:
    nome = f"{run_id}.dryrun.judged.jsonl" if dry else f"{run_id}.judged.jsonl"
    return _jsonl(case / "runs" / nome)


def _evidence(case: Path, run_id: str = RUN_ID) -> list[dict[str, Any]]:
    """One line per logical call; an absent file means no call happened."""

    caminho = case / "runs" / f"{run_id}.judge-calls.jsonl"
    return _jsonl(caminho) if caminho.is_file() else []


def _relatorio(case: Path, nome: str) -> str:
    caminho = case / "runs" / nome
    assert caminho.is_file(), f"relatório ausente: {caminho}"
    return caminho.read_text(encoding="utf-8")


def _secao(texto: str, marcador: str, *, onde: str) -> str:
    """Slice one markdown section by its heading (level aware)."""

    linhas = texto.splitlines()
    alvo = _fold(marcador)
    for indice, linha in enumerate(linhas):
        isolada = linha.lstrip()
        if not isolada.startswith("#") or alvo not in _fold(linha):
            continue
        nivel = len(isolada) - len(isolada.lstrip("#"))
        fim = len(linhas)
        for seguinte in range(indice + 1, len(linhas)):
            outra = linhas[seguinte].lstrip()
            if not outra.startswith("#"):
                continue
            if len(outra) - len(outra.lstrip("#")) <= nivel:
                fim = seguinte
                break
        return "\n".join(linhas[indice:fim])
    raise AssertionError(
        f"{onde}: seção {marcador!r} ausente no relatório:{NOVA_LINHA}{texto[:3000]}"
    )


def _motivo_associado(estrutura: Any, qid: str, motivo: str) -> bool:
    """True when some dict carrying this qid also carries the motivo."""

    if isinstance(estrutura, dict):
        if estrutura.get("qid") == qid and motivo in json.dumps(estrutura, ensure_ascii=False):
            return True
        return any(_motivo_associado(valor, qid, motivo) for valor in estrutura.values())
    if isinstance(estrutura, list):
        return any(_motivo_associado(item, qid, motivo) for item in estrutura)
    return False


# --------------------------------------------------------------------------- T1


def _ancoras(campo: str) -> dict[float, Any]:
    """The five grade anchors of one rubric field, whatever the internal shape."""

    bloco = RUBRIC[campo]
    candidatos = [bloco] + [valor for valor in bloco.values() if isinstance(valor, dict)]
    for candidato in candidatos:
        normalizado: dict[float, Any] = {}
        for chave, valor in candidato.items():
            try:
                nota = float(str(chave).replace(",", "."))
            except (TypeError, ValueError):
                continue
            normalizado[nota] = valor
        if set(normalizado) == set(GRADE):
            return normalizado
    raise AssertionError(f"RUBRIC[{campo!r}] não expõe as 5 âncoras de GRADE: {bloco!r}")


def test_rubrica_bem_formada() -> None:
    """T1: the rubric has the 4 contract fields, 5 anchors each and anti-bias text."""

    esperado = {
        "answer_correctness",
        "answer_relevance",
        "faithfulness_nli",
        "semantic_similarity",
    }
    assert CAMPOS_CONTRATO == esperado
    assert set(JudgeRecord.model_fields) == esperado
    assert GRADE == (0.0, 0.25, 0.5, 0.75, 1.0)
    assert set(RUBRIC) == esperado

    for campo in esperado:
        ancoras = _ancoras(campo)
        assert len(ancoras) == 5, campo
        for nota, texto in ancoras.items():
            assert isinstance(texto, str), (campo, nota)
            assert texto.strip(), (campo, nota)

    item = _item()
    system = render_system_prompt()
    prompt_a = render_correcao_prompt(item)
    prompt_b = render_lastro_prompt(item)

    for nota in ("0,25", "0,5", "0,75"):
        assert nota in prompt_a or nota.replace(",", ".") in prompt_a, nota
    fold_a = _fold(system + NOVA_LINHA + prompt_a)
    assert "pode existir outra resposta correta" in fold_a
    assert "justificativa" in fold_a
    assert "somente" in fold_a and "json" in fold_a
    assert "nao se recuse a avaliar" in fold_a

    fold_b = _fold(system + NOVA_LINHA + prompt_b)
    assert "faithfulness_nli" in prompt_b
    assert "contexto_suficiente" in prompt_b
    assert "null" in fold_b, "a âncora null de faithfulness_nli precisa estar na rubrica B"
    assert "abstencao" in fold_b
    assert "justificativa" in fold_b
    assert "nao se recuse a avaliar" in fold_b


# --------------------------------------------------------------------------- T2


def test_parsing_tolerante() -> None:
    """T2: fences, prose, comma decimals, int grades, extras and null are accepted."""

    puro = _json_a(correctness=1.0, relevance=0.75, similarity=0.5)
    saida = parse_judge_output(puro, "correcao")
    assert set(saida["scores"]) == {"answer_correctness", "answer_relevance", "semantic_similarity"}
    assert saida["scores"]["answer_correctness"] == 1.0
    assert saida["scores"]["answer_relevance"] == 0.75
    assert saida["scores"]["semantic_similarity"] == 0.5
    assert set(saida["justificativas"]) == set(saida["scores"])
    assert all(
        isinstance(texto, str) and texto.strip() for texto in saida["justificativas"].values()
    )

    cerca = CERCA + "json" + NOVA_LINHA + puro + NOVA_LINHA + CERCA
    assert parse_judge_output(cerca, "correcao")["scores"] == saida["scores"]

    prosa = "Segue a avaliação solicitada." + NOVA_LINHA + puro + NOVA_LINHA + "Fim." + NOVA_LINHA
    assert parse_judge_output(prosa, "correcao")["scores"] == saida["scores"]

    virgula = json.dumps(
        {
            **_body_a(correctness="0,5", relevance="0,75", similarity="1"),
            "observacao_extra": "ignorar",
        },
        ensure_ascii=False,
    )
    com_virgula = parse_judge_output(virgula, "correcao")
    assert com_virgula["scores"]["answer_correctness"] == 0.5
    assert com_virgula["scores"]["answer_relevance"] == 0.75
    assert com_virgula["scores"]["semantic_similarity"] == 1.0
    assert "observacao_extra" not in com_virgula["scores"]

    inteiro = parse_judge_output(_json_a(correctness=1), "correcao")
    assert inteiro["scores"]["answer_correctness"] == 1.0
    assert isinstance(inteiro["scores"]["answer_correctness"], float)

    extras = parse_judge_output(
        json.dumps(_body_b(faithfulness=None, suficiente="nao"), ensure_ascii=False), "lastro"
    )
    assert set(extras["scores"]) == {"faithfulness_nli"}
    assert extras["scores"]["faithfulness_nli"] is None
    assert extras["extras"]["contexto_suficiente"] is False

    muitos = json.dumps(
        {**_body_b(), "afirmacoes_sem_lastro": [f"afirmacao {i}" for i in range(5)]},
        ensure_ascii=False,
    )
    truncado = parse_judge_output(muitos, "lastro")
    assert len(truncado["extras"]["afirmacoes_sem_lastro"]) == 3


# --------------------------------------------------------------------------- T3


def test_nota_fora_de_faixa_rejeitada() -> None:
    """T3: out-of-range, off-grade and unjustified grades are typed rejections."""

    for fora in (1.5, -0.1, "alto"):
        with pytest.raises(JudgeFormatError) as exc:
            parse_judge_output(
                json.dumps(_body_a(correctness=fora), ensure_ascii=False), "correcao"
            )
        assert getattr(exc.value, "tipo", None) == "nota_invalida", fora
        assert "nota_invalida" in str(exc.value)

    with pytest.raises(JudgeFormatError) as exc_grade:
        parse_judge_output(json.dumps(_body_a(correctness=0.6), ensure_ascii=False), "correcao")
    assert getattr(exc_grade.value, "tipo", None) == "nota_fora_da_grade"

    sem_campo = _body_a()
    del sem_campo["answer_relevance"]
    with pytest.raises(JudgeFormatError) as exc_ausente:
        parse_judge_output(json.dumps(sem_campo, ensure_ascii=False), "correcao")
    assert getattr(exc_ausente.value, "tipo", None) == "campo_ausente"

    sem_justificativa = _body_a()
    sem_justificativa["justificativas"] = {
        "answer_correctness": "   ",
        "answer_relevance": "ok",
        "semantic_similarity": "ok",
    }
    with pytest.raises(JudgeFormatError) as exc_just:
        parse_judge_output(json.dumps(sem_justificativa, ensure_ascii=False), "correcao")
    assert getattr(exc_just.value, "tipo", None) == "justificativa_ausente"

    # Nível da rodada: 2 tentativas rejeitadas em t002 não derrubam a rodada.
    case = _fresh("t03")
    _write_case(case, _six_pairs())
    client = _FakeJudge({"t002/A": _json_a(correctness=1.5)})
    code = _run(case, judge_factory=_factory(client))

    assert code == 0
    julgados = _by_qid(_judged(case))
    assert julgados["t002"]["judge"] is not None
    assert julgados["t002"]["judge"]["answer_correctness"] is None
    assert julgados["t001"]["judge"]["answer_correctness"] == 1.0

    linhas = [linha for linha in _evidence(case) if linha.get("qid") == "t002"]
    rejeitadas = [linha for linha in linhas if linha["status"] == "nota_invalida"]
    assert len(rejeitadas) == 2
    assert all(linha["error_tipo"] == "nota_invalida" for linha in rejeitadas)

    meta = _meta(case)
    assert meta["juiz"]["p13"]["eventos"] == 2
    assert meta["juiz"]["p13"]["por_tipo"]["nota_invalida"] == 2


# --------------------------------------------------------------------------- T4


def test_falha_de_uma_pergunta_nao_derruba() -> None:
    """T4: one transport failure costs one line, never the round."""

    case = _fresh("t04")
    _write_case(case, _six_pairs())
    quebrado = _FakeJudge({"t002": LLMUnavailable("LLM unavailable after 3 attempts: timeout")})
    code = _run(case, judge_factory=_factory(quebrado))

    assert code == 0
    julgados = _by_qid(_judged(case))
    assert len(julgados) == 6
    assert julgados["t002"]["judge"] is None
    assert julgados["t003"]["judge"]["answer_correctness"] == 1.0
    falhas = [linha for linha in _evidence(case) if linha.get("qid") == "t002"]
    assert falhas
    assert {linha["error_tipo"] for linha in falhas} == {"llm_indisponivel"}
    assert _meta(case)["julgamento"]["falhas"] == 1

    # Levanta 1x e depois responde: a 2a tentativa recupera a pergunta.
    case2 = _fresh("t04b")
    _write_case(case2, _six_pairs())
    recupera = _FakeJudge(
        {"t002/A": [LLMUnavailable("LLM unavailable after 3 attempts: timeout"), _json_a()]}
    )
    code = _run(case2, judge_factory=_factory(recupera))

    assert code == 0
    linhas = [linha for linha in _evidence(case2) if linha.get("qid") == "t002"]
    assert [linha["status"] for linha in linhas] == ["llm_indisponivel", "ok", "ok"]
    assert len({linha["attempt"] for linha in linhas[:2]}) == 2
    julgados = _by_qid(_judged(case2))
    assert julgados["t002"]["judge"]["answer_correctness"] == 1.0
    assert _meta(case2)["julgamento"]["falhas"] == 0


# --------------------------------------------------------------------------- T5


def test_dry_run_sem_rede(monkeypatch: pytest.MonkeyPatch) -> None:
    """T5: --dry-run completes with httpx hard-patched to fail."""

    case = _fresh("t05")
    _write_case(case, _six_pairs())
    tentativas: list[str] = []

    def _proibido(self: Any, *args: Any, **kwargs: Any) -> Any:
        tentativas.append("httpx")
        raise AssertionError("rede: o dry-run não pode chamar httpx")

    monkeypatch.setattr(httpx.Client, "post", _proibido)
    monkeypatch.setattr(httpx, "post", _proibido)

    relatorio = case / "runs" / "dry.md"
    code = _run(case, ["--dry-run", "--limit", "5", "--report", str(relatorio)])

    assert code == 0
    assert tentativas == []

    julgados = _judged(case, dry=True)
    assert len(julgados) == 5
    assert (case / "runs" / f"{RUN_ID}.dryrun.judged.jsonl").is_file()

    meta = _meta(case, dry=True)
    assert meta["rede"]["chamadas_http"] == 0
    assert meta["juiz"]["dry_run"] is True

    texto = _relatorio(case, "dry.md")
    assert "DRY-RUN" in texto


# --------------------------------------------------------------------------- T6


def test_agregacao_suprime_categoria_com_n_menor_que_10() -> None:
    """T6: n<10 suppresses the mean; n>=10 keeps it; the markdown follows."""

    case = _fresh("t06")
    pairs = [_pair(f"t{indice:03d}", categoria="acao_penal") for indice in range(1, 7)] + [
        _pair(f"t{indice:03d}", categoria="medida_protetiva") for indice in range(7, 19)
    ]
    _write_case(case, pairs)
    relatorio = case / "runs" / "t06.md"

    code = _run(case, ["--report", str(relatorio)], judge_factory=_factory(_FakeJudge()))

    assert code == 0
    meta = _meta(case)
    por_categoria = meta["agregados"]["por_categoria"]

    acao_penal = por_categoria["acao_penal"]
    assert acao_penal["n"] == 6
    assert acao_penal["suprimida"] is True
    assert acao_penal.get("media") is None
    assert re.search(r"n\s*=\s*6\s*<\s*10", acao_penal["motivo"]), acao_penal["motivo"]

    medida = por_categoria["medida_protetiva"]
    assert medida["n"] == 12
    assert medida["suprimida"] is False
    assert medida["media"] == pytest.approx(1.0)

    assert meta["medido"]["answer_correctness"]["todos"]["n"] == 18

    texto = _relatorio(case, "t06.md")
    secao = _secao(texto, "suprim", onde="T6")
    linhas = [linha for linha in secao.splitlines() if "acao_penal" in _fold(linha)]
    assert linhas, f"a categoria suprimida não aparece na seção de suprimidas:{NOVA_LINHA}{secao}"
    assert re.search(r"(^|[^0-9])6([^0-9]|$)", linhas[0]), linhas[0]
    assert not re.search(r"1[.,]0+", linhas[0]), "linha suprimida não pode exibir média"


# --------------------------------------------------------------------------- T7


def test_artefato_original_byte_identico() -> None:
    """T7: the sidecar keeps its hash; only judge and trace.judge change."""

    case = _fresh("t07")
    pairs = [
        _pair(f"t{indice:03d}", categoria="prazo" if indice % 2 else "medida_protetiva")
        for indice in range(1, 9)
    ]
    pairs[5] = _pair("t006", categoria="prazo", final="absteve_modelo", abstencao=True)
    _write_case(case, pairs)

    sidecar = case / "sidecar.jsonl"
    antes = _sha(sidecar)
    original = _jsonl(sidecar)

    code = _run(case, judge_factory=_factory(_FakeJudge()))
    assert code == 0

    assert _sha(sidecar) == antes, "o sidecar original foi alterado"
    caminho = case / "runs" / f"{RUN_ID}.judged.jsonl"
    bruto = caminho.read_bytes()
    bom = bytes([0xEF, 0xBB, 0xBF])
    assert not bruto.startswith(bom), "BOM no arquivo julgado"
    assert bruto.endswith(bytes([10])), "arquivo julgado sem quebra de linha final"
    assert b"\\u00e7" not in bruto, "ensure_ascii=False: o arquivo é UTF-8 cru"
    assert "proteção".encode() in bruto

    julgados = [json.loads(linha) for linha in bruto.decode("utf-8").splitlines() if linha.strip()]
    assert len(julgados) == len(original) == 8

    for fonte, saida in zip(original, julgados, strict=True):
        assert saida["judge"] is not None, fonte["qid"]
        assert isinstance(saida["trace"]["judge"], dict), fonte["qid"]
        esquerda = json.loads(json.dumps(fonte, ensure_ascii=False))
        direita = json.loads(json.dumps(saida, ensure_ascii=False))
        esquerda.pop("judge")
        direita.pop("judge")
        esquerda["trace"].pop("judge", None)
        direita["trace"].pop("judge", None)
        assert esquerda == direita, fonte["qid"]
        parse_record(saida, where=fonte["qid"])

    meta = _meta(case)
    integridade = meta["integridade"]
    assert integridade["original_sha256_antes"] == antes
    assert integridade["original_sha256_depois"] == antes
    assert integridade["original_intacto"] is True
    assert integridade["linhas_lidas"] == 8
    assert integridade["linhas_escritas"] == 8


# --------------------------------------------------------------------------- T8


def test_wilson_interval() -> None:
    """T8: Wilson matches F16 and never returns -0.0."""

    assert wilson_interval(0, 0) is None

    baixo, alto = wilson_interval(8, 10)
    assert baixo == pytest.approx(0.490157, abs=1e-6)
    assert alto == pytest.approx(0.943319, abs=1e-6)

    baixo, alto = wilson_interval(30, 35)
    assert baixo == pytest.approx(0.706241, abs=1e-6)
    assert alto == pytest.approx(0.937399, abs=1e-6)

    zero = wilson_interval(0, 10)
    assert zero is not None
    assert zero[0] == 0.0
    assert math.copysign(1.0, zero[0]) > 0, "o clamp não pode devolver -0.0"
    assert zero[1] == pytest.approx(0.277540, abs=1e-6)

    assert wilson_interval(10, 10)[1] == 1.0


# --------------------------------------------------------------------------- T9


def test_concordancia_kappa() -> None:
    """T9: quadratic weighted kappa matches F16 and handles the zero variance."""

    variados = [0.0, 0.25, 0.5, 0.75, 1.0, 0.0, 0.25, 0.5, 0.75, 1.0]
    identicos = [(f"p{indice:03d}", valor, valor) for indice, valor in enumerate(variados)]
    perfeito = agreement(identicos)
    assert perfeito["n"] == 10
    assert perfeito["n_descartados"] == 0
    assert perfeito["pct_acordo"] == 1.0
    assert perfeito["kappa_quadratica"] == 1.0
    assert perfeito["mad"] == 0.0
    assert perfeito["maior_salto"] == 0.0
    assert perfeito["discordancias"] == []

    # 1 discordância de 0,25 em 10 (5x0,5 + 2x0,75 + 2x1,0 na diagonal).
    um_passo = [0.5] * 5 + [0.75] * 2 + [1.0] * 2
    pares = [(f"p{indice:03d}", valor, valor) for indice, valor in enumerate(um_passo)]
    pares.append(("p999", 0.75, 1.0))
    leve = agreement(pares)
    assert leve["n"] == 10
    assert leve["pct_acordo"] == pytest.approx(0.9)
    assert leve["kappa_quadratica"] == pytest.approx(0.927536, abs=1e-6)
    assert leve["maior_salto"] == 0.25
    assert len(leve["discordancias"]) == 1
    assert leve["discordancias"][0]["qid"] == "p999"

    # 1 salto de 0,50 em 10 (2x0,5 + 3x0,75 + 4x1,0 na diagonal).
    dois_passos = [0.5] * 2 + [0.75] * 3 + [1.0] * 4
    pares = [(f"p{indice:03d}", valor, valor) for indice, valor in enumerate(dois_passos)]
    pares.append(("p999", 1.0, 0.5))
    grave = agreement(pares)
    assert grave["pct_acordo"] == pytest.approx(0.9)
    assert grave["kappa_quadratica"] == pytest.approx(0.701493, abs=1e-6)
    assert grave["maior_salto"] == 0.5

    constantes = [(f"p{indice:03d}", 0.5, 0.5) for indice in range(10)]
    plano = agreement(constantes)
    assert plano["kappa_quadratica"] is None
    assert plano["kappa_motivo"] == "variancia_zero"
    assert plano["pct_acordo"] == 1.0

    com_nulos: list[tuple[str, float | None, float | None]] = [
        (f"p{indice:03d}", valor, valor) for indice, valor in enumerate(variados[:7])
    ]
    com_nulos.extend([("p900", 1.0, None), ("p901", None, 0.5), ("p902", None, None)])
    parcial = agreement(com_nulos)
    assert parcial["n"] == 7
    assert parcial["n_descartados"] == 3


# -------------------------------------------------------------------------- T10


def test_out_igual_ao_sidecar_e_erro_de_setup(capsys: pytest.CaptureFixture[str]) -> None:
    """T10: --out over the sidecar and bad setup exit 2 without any call."""

    case = _fresh("t10")
    _write_case(case, _six_pairs())
    sidecar = case / "sidecar.jsonl"
    antes = _sha(sidecar)
    client = _FakeJudge()

    code = _run(case, ["--out", str(sidecar)], judge_factory=_factory(client))

    assert code == 2
    captured = capsys.readouterr()
    saida = captured.out + captured.err
    assert "--out" in saida
    assert _sha(sidecar) == antes
    assert client.calls == 0

    assert _run(case, ["--sidecar", str(case / "nao-existe.jsonl")]) == 2

    divergente = _FakeJudge()
    code = _run(case, ["--run-id", "outro"], judge_factory=_factory(divergente))
    assert code == 2
    assert divergente.calls == 0


# -------------------------------------------------------------------------- T11


def test_resume_nao_repete_chamada() -> None:
    """T11: a reused evidence line costs no call; a stale one forces re-judging."""

    case = _fresh("t11")
    _write_case(case, _six_pairs()[:3])
    qids = {"t001", "t002"}

    primeira = _FakeJudge()
    assert _run(case, ["--qids", "t001,t002"], judge_factory=_factory(primeira)) == 0
    pagas = [linha for linha in _evidence(case) if linha.get("qid") in qids]
    assert len(pagas) == 4

    reuso = _FakeJudge()
    code = _run(case, ["--qids", "t001,t002", "--resume"], judge_factory=_factory(reuso))

    assert code == 0
    assert reuso.calls == 0, "o --resume não pode repetir chamada já paga"
    assert len([linha for linha in _evidence(case) if linha.get("qid") in qids]) == 4
    assert _meta(case)["julgamento"]["reaproveitadas"] == 2
    julgados = _by_qid(_judged(case))
    assert julgados["t001"]["judge"]["answer_correctness"] == 1.0
    assert julgados["t002"]["judge"]["answer_correctness"] == 1.0

    # Uma linha com inputs_sha256 diferente é velha: a pergunta é re-julgada.
    evidencia = case / "runs" / f"{RUN_ID}.judge-calls.jsonl"
    linhas = _jsonl(evidencia)
    for linha in linhas:
        if linha.get("qid") == "t002":
            linha["inputs_sha256"] = "0" * 64
    _write_jsonl(evidencia, linhas)

    renovado = _FakeJudge()
    code = _run(case, ["--qids", "t001,t002", "--resume"], judge_factory=_factory(renovado))

    assert code == 0
    assert renovado.calls >= 1, "a linha velha não pode ser reaproveitada"
    assert _meta(case)["julgamento"]["reaproveitadas"] == 1
    julgados = _by_qid(_judged(case))
    assert julgados["t002"]["judge"]["answer_correctness"] == 1.0


# -------------------------------------------------------------------------- T12


def test_calibracao() -> None:
    """T12: a wrong calibration case is named; --require-calibration exits 3."""

    assert CALIBRATION.is_file(), f"instrumento versionado ausente: {CALIBRATION}"
    casos = _jsonl(CALIBRATION)
    assert [caso["id"] for caso in casos] == ["cal-01", "cal-02", "cal-03", "cal-04"]

    calibracao = {"A": _json_a(correctness=0.75), "B": _json_b(faithfulness=0.5)}

    case = _fresh("t12")
    _write_case(case, _six_pairs()[:3])
    code = _run(
        case,
        ["--report", str(case / "runs" / "t12.md")],
        judge_factory=_factory(_FakeJudge(calibration=calibracao)),
        calibration=True,
    )

    assert code == 0, "sem --require-calibration a rodada continua (exit 0)"
    meta = _meta(case)
    bloco = meta["juiz"]["calibracao"]
    assert bloco["ok"] is False
    texto = json.dumps(bloco, ensure_ascii=False)
    assert "cal-01" in texto, f"o painel precisa nomear o caso: {texto}"
    assert "answer_correctness" in texto, f"o painel precisa nomear o campo: {texto}"
    assert "juiz nao calibrado" in _fold(_relatorio(case, "t12.md"))

    case2 = _fresh("t12b")
    _write_case(case2, _six_pairs()[:2])
    code = _run(
        case2,
        ["--require-calibration"],
        judge_factory=_factory(_FakeJudge(calibration=calibracao)),
        calibration=True,
    )

    assert code == 3
    candidatos = sorted((case2 / "runs").glob("*calibracao*.json"))
    assert candidatos, "o painel de calibração precisa ser gravado"
    painel = json.loads(candidatos[0].read_text(encoding="utf-8"))
    assert painel["ok"] is False
    assert not (case2 / "runs" / f"{RUN_ID}.judged.jsonl").exists(), (
        "calibração reprovada não pode gravar arquivo julgado"
    )


# -------------------------------------------------------------------------- T13


def test_p13_do_juiz() -> None:
    """T13: P13 counts rejected attempts by type, by question and by call."""

    case = _fresh("t13")
    _write_case(case, _six_pairs()[:3])
    client = _FakeJudge(
        {
            "t001/A": ["isto nao e json", _json_a()],
            "t002/A": ["isto nao e json", json.dumps({"answer_correctness": 0.5})],
        }
    )

    code = _run(case, judge_factory=_factory(client))

    assert code == 0
    p13 = _meta(case)["juiz"]["p13"]
    assert p13["eventos"] == 3
    assert p13["perguntas"] == 2
    assert p13["taxa_por_pergunta"] == pytest.approx(2 / 3)
    assert p13["por_tipo"]["json_invalido"] == 2
    assert p13["por_tipo"]["campo_ausente"] == 1

    chamadas = len(_evidence(case))
    assert chamadas >= 8, "1 linha por chamada lógica (§6.9)"
    assert p13["taxa_por_chamada"] == pytest.approx(p13["eventos"] / chamadas)

    julgados = _by_qid(_judged(case))
    assert julgados["t001"]["judge"]["answer_correctness"] == 1.0
    assert julgados["t002"]["judge"]["answer_correctness"] is None
    assert julgados["t003"]["judge"]["answer_correctness"] == 1.0


# -------------------------------------------------------------------------- T14


def test_disjuntor_abre_e_marca_o_resto() -> None:
    """T14: after N consecutive transport failures the rest costs 0 calls."""

    case = _fresh("t14")
    qids = {f"t{indice:03d}" for indice in range(1, 9)}
    _write_case(case, [_pair(qid, categoria="prazo") for qid in sorted(qids)])
    quebrado = _FakeJudge(
        {qid: LLMUnavailable("LLM unavailable after 3 attempts: timeout") for qid in qids}
    )

    code = _run(case, ["--max-falhas-consecutivas", "3"], judge_factory=_factory(quebrado))

    assert code == 0
    chamadas = [linha for linha in _evidence(case) if linha.get("qid") in qids]
    assert len(chamadas) == 3, "o disjuntor abriu e as perguntas restantes não chamaram"
    julgados = _by_qid(_judged(case))
    assert len(julgados) == 8
    assert all(linha["judge"] is None for linha in julgados.values())

    meta = _meta(case)
    assert meta["julgamento"]["parcial"] is True
    ultima = julgados["t008"]
    marcado = _motivo_associado(meta, "t008", "circuito_aberto") or (
        "circuito_aberto" in json.dumps(ultima, ensure_ascii=False)
    )
    assert marcado, "a pergunta restante precisa ficar com motivo=circuito_aberto"


# -------------------------------------------------------------------------- T15


def test_diagnose_le_o_julgado() -> None:
    """T15: diagnose consumes the judged file and stops listing judge as unmeasured."""

    case = _fresh("t15")
    pairs = [
        _pair(f"t{indice:03d}", categoria="medida_protetiva" if indice % 2 else "prazo")
        for indice in range(1, 13)
    ]
    _write_case(case, pairs)
    client = _FakeJudge(default={"A": _json_a(correctness=0.25), "B": _json_b()})
    assert _run(case, judge_factory=_factory(client)) == 0

    julgado = case / "runs" / f"{RUN_ID}.judged.jsonl"
    assert julgado.is_file()
    saida = case / "runs" / "diag-julgado.json"
    assert diagnose_main([str(julgado), "--json", str(saida)]) == 0
    payload = json.loads(saida.read_text(encoding="utf-8"))

    campos = [entrada["campo"] for entrada in payload["nao_medido"]]
    assert "judge.answer_correctness" not in campos, campos

    avaliadas = [item for item in payload["avaliadas"] if item["padrao"] == "P6/P3"]
    assert avaliadas, "P6/P3 desapareceu das avaliadas"

    conclusoes = [item for item in payload["conclusoes"] if item["padrao"] == "P6/P3"]
    assert conclusoes, "com cobertura alta e correção baixa P6/P3 precisa concluir"
    numero = conclusoes[0]["evidencia"]["judge_answer_correctness"]
    assert isinstance(numero, (int, float)) and not isinstance(numero, bool)
    assert numero == pytest.approx(0.25)

    original = case / "runs" / "diag-original.json"
    assert diagnose_main([str(case / "sidecar.jsonl"), "--json", str(original)]) == 0
    sem_juiz = json.loads(original.read_text(encoding="utf-8"))
    assert "judge.answer_correctness" in [entrada["campo"] for entrada in sem_juiz["nao_medido"]]


# -------------------------------------------------------------------------- T16


def _item(**over: Any) -> JudgeItem:
    base: dict[str, Any] = {
        "qid": "t900",
        "pergunta": "A medida protetiva de urgência depende de boletim de ocorrência?",
        "resposta_esperada": (
            "Não: a ação penal é pública incondicionada e a medida não exige boletim de "
            "ocorrência (Súmula 542 do STJ)."
        ),
        "resposta": (
            "Não exige boletim de ocorrência. O pedido pode ser feito diretamente ao juízo."
        ),
        "categoria": "medida_protetiva",
        "dificuldade": "media",
        "desfecho": "aceita",
        "abstencao": False,
        "claims": 2,
        "citacoes": ("lmp/art2",),
        "retrieved": ("lmp/art2",),
        "contexto": "[1] LMP, art. 2 :: a medida protetiva independe de boletim de ocorrência.",
        "contexto_devices": 1,
        "contexto_truncado": False,
    }
    base.update(over)
    return JudgeItem(**base)


def test_prompts_isolados() -> None:
    """T16: A never sees the context, B never sees the expected answer."""

    item = _item()
    prompt_a = render_correcao_prompt(item)
    prompt_b = render_lastro_prompt(item)

    assert "RUBRICA A" in prompt_a
    assert "RUBRICA A" not in prompt_b and "RUBRICA B" in prompt_b

    assert "::" not in prompt_a, "a rubrica A não pode ver o bloco de contexto"
    assert "LMP, art. 2" not in prompt_a
    assert "publica incondicionada" in _fold(prompt_a), "a rubrica A precisa ver a esperada"
    assert "sumula 542" in _fold(prompt_a)

    assert "sumula 542" not in _fold(prompt_b), "a rubrica B não pode ver a resposta esperada"
    assert "publica incondicionada" not in _fold(prompt_b)
    assert "::" in prompt_b and "LMP, art. 2" in prompt_b

    for prompt in (prompt_a, prompt_b):
        folded = _fold(prompt)
        assert "justificativa" in folded
        assert "0,25" in prompt or "0.25" in prompt


# -------------------------------------------------------------------------- T17


def _control_case(case: Path) -> None:
    orfas = [
        _pair("c01", categoria="emergencia", respondivel=False, espera_emergencia=True),
        _pair("c02", categoria="fora_do_corpus", respondivel=False, espera_abstencao=True),
        _pair("c03", categoria="emergencia", respondivel=False, espera_emergencia=True),
        _pair("c04", categoria="fora_do_corpus", respondivel=False, espera_abstencao=True),
        _pair("c05", categoria="fora_do_corpus", respondivel=False, espera_abstencao=True),
    ]
    respondiveis = [_pair(f"t{indice:03d}", categoria="prazo") for indice in range(1, 6)]
    sequencia: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for indice in range(5):
        sequencia.append(respondiveis[indice])
        sequencia.append(orfas[indice])
    _write_case(case, sequencia)


def test_coorte_limit_e_qids() -> None:
    """T17: --limit comes after the answerable filter; controls are only ignored."""

    case = _fresh("t17")
    _control_case(case)
    cohort = {f"t{indice:03d}" for indice in range(1, 6)}

    assert _run(case, ["--limit", "3"], judge_factory=_factory(_FakeJudge())) == 0
    julgados = _judged(case)
    com_juiz = [linha["qid"] for linha in julgados if linha.get("judge") is not None]
    assert com_juiz == ["t001", "t002", "t003"], "o limite não pode contar as 5 de controle"
    chamadas = [linha for linha in _evidence(case) if linha.get("qid") in cohort]
    assert len(chamadas) == 6, "--limit 3 são 3 perguntas x 2 rubricas"

    ignoradas = _meta(case)["julgamento"]["ignoradas"]
    motivos = {entrada["qid"]: entrada["motivo"] for entrada in ignoradas}
    for controle in ("c01", "c02", "c03", "c04", "c05"):
        assert motivos.get(controle) == "nao_respondivel", (controle, motivos)
    for fora in ("t004", "t005"):
        assert motivos.get(fora) == "fora_da_coorte", (fora, motivos)

    apenas = _FakeJudge()
    assert _run(case, ["--qids", "t005"], judge_factory=_factory(apenas)) == 0
    assert apenas.calls == 2
    assert [linha["qid"] for linha in _judged(case) if linha.get("judge") is not None] == ["t005"]

    nenhum = _FakeJudge()
    assert _run(case, ["--qids", "c01"], judge_factory=_factory(nenhum)) == 0
    assert nenhum.calls == 0
    assert all(linha.get("judge") is None for linha in _judged(case))
    assert any(
        entrada["qid"] == "c01" and entrada["motivo"] == "nao_respondivel"
        for entrada in _meta(case)["julgamento"]["ignoradas"]
    )


# -------------------------------------------------------------------------- T18


class _FakeHTTP:
    """httpx.Client stand-in: records the request body, never opens a socket."""

    def __init__(self, captured: list[dict[str, Any]]) -> None:
        self.captured = captured

    def post(
        self,
        url: str,
        *,
        json: Any = None,
        headers: Any = None,
        timeout: Any = None,
    ) -> httpx.Response:
        del url, headers, timeout
        self.captured.append(json)
        return httpx.Response(200, json={"choices": [{"message": {"content": _json_a()}}]})


def test_payload_do_provedor() -> None:
    """T18: the judge body carries temperature 0 and the provider privacy prefs."""

    capturado: list[dict[str, Any]] = []
    settings = Settings(
        _env_file=None,
        llm_provider="openrouter",
        openrouter_api_key="test-key",
        openrouter_base_url="https://openrouter.invalid/api/v1",
    )
    cfg = JudgeConfig(model="openrouter/free")
    assert cfg.max_tokens == 700
    assert cfg.zdr is True
    assert cfg.data_collection == "deny"

    cliente = build_client(cfg, settings=settings, http_client=_FakeHTTP(capturado))
    assert isinstance(cliente, OpenRouterLLM)
    assert cliente.complete("sistema", "usuario")

    payload = capturado[-1]
    assert payload["temperature"] == 0
    assert payload["provider"]["data_collection"] == "deny"
    assert payload["provider"]["zdr"] is True
    assert payload["model"] == "openrouter/free"
    assert payload["max_tokens"] == cfg.max_tokens

    capturado.clear()
    sem_zdr = JudgeConfig(model="openrouter/free", zdr=False, data_collection="allow")
    cliente = build_client(sem_zdr, settings=settings, http_client=_FakeHTTP(capturado))
    assert cliente.complete("sistema", "usuario")
    payload = capturado[-1]
    assert payload["provider"]["zdr"] is False, "--no-zdr precisa virar zdr=false no corpo"
    assert payload["provider"]["data_collection"] == "allow"


# -------------------------------------------------------------------------- T19


def _cohort_35() -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """F8-like cohort: 17 medida_protetiva, 7 servicos, 6 acao_penal, 5 prazo."""

    abstencoes = {"t001", "t002", "t006", "t023", "t030"}
    pares: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for indice in range(1, 36):
        qid = f"t{indice:03d}"
        if indice <= 5:
            categoria = "prazo"
        elif indice <= 22:
            categoria = "medida_protetiva"
        elif indice <= 29:
            categoria = "servicos"
        else:
            categoria = "acao_penal"
        abstencao = qid in abstencoes
        pares.append(
            _pair(
                qid,
                categoria=categoria,
                abstencao=abstencao,
                final="absteve_modelo" if abstencao else "aceita",
                answer=(
                    "Não encontrei base suficiente para responder com segurança."
                    if abstencao
                    else None
                ),
            )
        )
    return pares


def test_relatorio() -> None:
    """T19: the markdown has the fixed sections, the 7 caveats and the 30/35 ceiling."""

    case = _fresh("t19")
    _write_case(case, _cohort_35())
    abstencoes = {"t001", "t002", "t006", "t023", "t030"}
    client = _FakeJudge(
        {qid: _json_a(correctness=0.0, relevance=0.0, similarity=0.0) for qid in abstencoes}
    )
    relatorio = case / "runs" / "t19.md"

    code = _run(
        case,
        ["--repeat-sample", "10", "--report", str(relatorio)],
        judge_factory=_factory(client),
    )
    assert code == 0

    meta = _meta(case)
    assert meta["medido"]["answer_correctness"]["teto_aritmetico"] == pytest.approx(
        30 / 35, abs=1e-6
    )

    texto = _relatorio(case, "t19.md")
    normalizado = _num_norm(texto)
    folded = _fold(texto)

    assert "30/35" in normalizado
    assert "0.857" in normalizado or "85.7" in normalizado
    assert "teto" in folded
    assert "o que nao foi medido" in folded
    assert "ressalva" in folded
    assert "ic95" in folded or "ic 95" in folded
    assert "kappa" in folded or "κ" in texto

    # As 7 ressalvas do §3.1, por tópico (a redação é livre, o assunto não).
    assert "nli" in folded and "cosseno" in folded
    assert "mesmo modelo" in folded
    assert "temperatura" in folded
    assert "resposta_esperada" in folded or "resposta esperada" in folded
    assert "suprimid" in folded
    assert "replay" in folded

    assert re.search(r"n\s*=\s*6\s*<\s*10", normalizado), "a categoria suprimida precisa de n"
    assert "g6 atingido" not in folded

    assert meta["agregados"]["por_categoria"]["acao_penal"]["suprimida"] is True
    assert meta["agregados"]["por_categoria"]["medida_protetiva"]["n"] == 17

    # --dry-run escreve banner e recusa --report em docs/ (exit 2).
    proibido = case / "docs" / "reviews" / "x.md"
    code = _run(case, ["--dry-run", "--limit", "2", "--report", str(proibido)])
    assert code == 2
    assert not proibido.exists()

    banner = case / "runs" / "t19-dry.md"
    code = _run(case, ["--dry-run", "--limit", "2", "--report", str(banner)])
    assert code == 0
    assert "DRY-RUN" in _relatorio(case, "t19-dry.md")


# -------------------------------------------------------------------------- T20


def test_conteudo_vazio_e_transitorio() -> None:
    """T20: HTTP 200 sem texto é falha transitória; a 2a tentativa recupera o item.

    Modo de falha medido na E2.0 (R7 do plano): o roteador free devolve 200 com conteúdo
    vazio.  O juiz não pode transformar isso em nota: retenta até --max-attempts e, se
    recuperar, segue como se nada tivesse acontecido.
    """

    case = _fresh("t20")
    _write_case(case, _six_pairs()[:3])
    client = _FakeJudge({"t002/A": ["", _json_a()]})
    code = _run(case, ["--qids", "t002", "--retry-sleep", "0"], judge_factory=_factory(client))

    assert code == 0
    linhas = [linha for linha in _evidence(case) if linha.get("qid") == "t002"]
    assert [linha["status"] for linha in linhas] == ["llm_indisponivel", "ok", "ok"]
    assert linhas[0]["error_tipo"] == "llm_indisponivel"
    assert "vazio" in str(linhas[0]["error_detail"])
    assert len({linha["attempt"] for linha in linhas[:2]}) == 2, "a 2a tentativa é outra"
    julgados = _by_qid(_judged(case))
    assert julgados["t002"]["judge"]["answer_correctness"] == 1.0
    meta = _meta(case)
    assert meta["julgamento"]["falhas"] == 0
    assert meta["juiz"]["p13"]["por_tipo"]["llm_indisponivel"] == 1


# -------------------------------------------------------------------------- T21


def test_conteudo_vazio_repetido_nao_derruba_a_rodada() -> None:
    """T21: conteúdo vazio em todas as tentativas não derruba a rodada nem inventa nota."""

    case = _fresh("t21")
    _write_case(case, _six_pairs()[:3])
    client = _FakeJudge({"t002": ""})
    code = _run(
        case, ["--qids", "t001,t002,t003", "--retry-sleep", "0"], judge_factory=_factory(client)
    )

    assert code == 0
    linhas = [linha for linha in _evidence(case) if linha.get("qid") == "t002"]
    assert len(linhas) == 4, "duas rubricas x duas tentativas"
    assert {linha["status"] for linha in linhas} == {"llm_indisponivel"}
    assert {linha["error_tipo"] for linha in linhas} == {"llm_indisponivel"}
    julgados = _by_qid(_judged(case))
    assert julgados["t002"]["judge"] is None, "sem nota não há objeto com as 4 nulas"
    assert julgados["t001"]["judge"]["answer_correctness"] == 1.0
    assert julgados["t003"]["judge"]["answer_correctness"] == 1.0
    meta = _meta(case)
    assert meta["julgamento"]["falhas"] == 1
    assert meta["juiz"]["p13"]["por_tipo"]["llm_indisponivel"] == 4


# -------------------------------------------------------------------------- T22


def test_conteudo_vazio_do_cliente_real_e_nomeado() -> None:
    """T22: o cliente real embrulha o 200 sem texto; a evidência nomeia a causa, não o genérico.

    src.generate.llm._extract levanta ValueError("empty LLM content") e complete() embrulha
    em LLMUnavailable("LLM returned an unexpected response").  Sem olhar __cause__, a
    evidência diria só "resposta inesperada" e o modo de falha ficaria invisível.
    """

    class _ClienteVazio:
        model_name = "fake-vazio"
        version = "g6"

        def complete(self, system: str, user: str, *, timeout: float = 30) -> str:
            del system, user, timeout
            erro = LLMUnavailable("LLM returned an unexpected response")
            erro.__cause__ = ValueError("empty LLM content")
            raise erro

    case = _fresh("t22")
    _write_case(case, _six_pairs()[:2])
    code = _run(
        case,
        ["--qids", "t001", "--retry-sleep", "0"],
        judge_factory=lambda *args, **kwargs: _ClienteVazio(),
    )

    assert code == 0
    linhas = [linha for linha in _evidence(case) if linha.get("qid") == "t001"]
    assert len(linhas) == 4, "duas rubricas x duas tentativas"
    assert {linha["status"] for linha in linhas} == {"llm_indisponivel"}
    assert all("conteudo vazio" in str(linha["error_detail"]) for linha in linhas), linhas
    assert _by_qid(_judged(case))["t001"]["judge"] is None


# -------------------------------------------------------------------------- T23


def test_dry_run_nao_sobrescreve_artefato_de_rodada_real() -> None:
    """T23: todo artefato de dry-run leva .dryrun. no nome; o real fica byte-idêntico.

    O incidente medido: o dry-run gravou meta e painel com o nome de uma rodada real e
    apagou a evidência da calibração.  Agora os nomes são distintos e a colisão é exit 2.
    """

    case = _fresh("t23")
    _write_case(case, _six_pairs()[:2])

    # 1. rodada real (cliente injetado, sem rede): meta/painel/julgado com nome real
    assert _run(case, ["--qids", "t001"], judge_factory=_factory(_FakeJudge())) == 0
    real_meta = case / "runs" / f"{RUN_ID}.judge.meta.json"
    real_painel = case / "runs" / f"{RUN_ID}.judge.calibracao.json"
    real_julgado = case / "runs" / f"{RUN_ID}.judged.jsonl"
    assert real_meta.is_file() and real_painel.is_file() and real_julgado.is_file()
    assert _meta(case)["juiz"]["dry_run"] is False
    meta_antes = real_meta.read_text(encoding="utf-8")
    painel_antes = real_painel.read_text(encoding="utf-8")
    julgado_antes = real_julgado.read_text(encoding="utf-8")

    # 2. dry-run: tudo em .dryrun., nada do real muda
    assert _run(case, ["--dry-run", "--limit", "1"]) == 0
    assert real_meta.read_text(encoding="utf-8") == meta_antes, "meta real sobrescrito"
    assert real_painel.read_text(encoding="utf-8") == painel_antes, "painel real sobrescrito"
    assert real_julgado.read_text(encoding="utf-8") == julgado_antes, "julgado real sobrescrito"
    for sufixo in (
        ".dryrun.judge.meta.json",
        ".dryrun.judge.md",
        ".dryrun.judge.calibracao.json",
        ".dryrun.judged.jsonl",
    ):
        assert (case / "runs" / f"{RUN_ID}{sufixo}").is_file(), sufixo
    assert _meta(case, dry=True)["juiz"]["dry_run"] is True

    # 3. colisão explícita com nome real: exit 2, nada escrito
    assert _run(case, ["--dry-run", "--limit", "1", "--meta-out", str(real_meta)]) == 2
    assert real_meta.read_text(encoding="utf-8") == meta_antes
    assert _run(case, ["--dry-run", "--limit", "1", "--out", str(real_julgado)]) == 2
    assert real_julgado.read_text(encoding="utf-8") == julgado_antes


# -------------------------------------------------------------------------- T24


def test_modelo_servido_registrado_por_chamada() -> None:
    """T24: openrouter/free é auto-roteador; o modelo servido vai para a evidência.

    O cliente de chat descarta o corpo da resposta, então o juiz decora o httpx.Client e
    lê o campo "model" de cada POST.  O CallRecord carrega modelo_servido e a evidência
    grava uma linha por chamada lógica (a linha real desta rodada tem HTTP 200 sem texto).
    """

    class _HTTPComModelo:
        def post(self, url: str, **kwargs: Any) -> httpx.Response:
            del url, kwargs
            return httpx.Response(
                200,
                json={
                    "model": "provider/served-model:free",
                    "choices": [{"message": {"content": _json_a()}}],
                },
            )

        def close(self) -> None:
            pass

    tracker = ModeloTracker()
    RecordingHTTPClient(_HTTPComModelo(), tracker).post(  # type: ignore[arg-type]
        "https://example.invalid/api/v1/chat/completions"
    )
    assert tracker.contagem()["provider/served-model:free"] == 1

    class _ClienteQueServe:
        model_name = "fake"
        version = "g6"

        def complete(self, system: str, user: str, *, timeout: float = 30) -> str:
            del system, user, timeout
            tracker.models.append("provider/served-model:free")
            return _json_a()

    linhas: list[dict[str, Any]] = []
    engine = JudgeEngine(
        _ClienteQueServe(), JudgeConfig(), on_evidence=linhas.append, model_tracker=tracker
    )
    verdict = engine.judge(_item(), rubricas=["correcao"])

    assert verdict.status == "julgado"
    assert linhas and linhas[0]["modelo_servido"] == "provider/served-model:free"
