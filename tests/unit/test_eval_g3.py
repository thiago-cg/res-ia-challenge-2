"""RED tests for E2.3 / G3: separar citation_groundedness de gold_citation_share.

Fase RED do item E2.3 (plano aprovado em .diag/etapa2/2.3/plan.md §3).

Estado esperado ANTES da implementação (§3.1, coluna "antes"): G3-01..G3-04
falham com ImportError (os dois nomes ainda não existem em
src.eval.metrics); G3-06/G3-07 falham com AttributeError (o relatório ainda
não tem os campos); G3-08 falha com KeyError; G3-09..G3-16 falham com
AttributeError, AssertionError ou "DID NOT RAISE".  G3-05 é GUARDA: passa
hoje e tem de continuar passando — vermelho ali significa que
citation_precision foi reinterpretada (risco 9 da §6).

O import dos nomes novos é tardio (metricas_g3), não no topo do módulo: um
ImportError na coleta derrubaria o arquivo inteiro e a guarda G3-05 cairia
junto com o RED, contra o critério A7.

Protocolo do host (§3): sem tmp_path; raiz .agwork/2.3/ criada com
Path.mkdir(parents=True, exist_ok=True); UTF-8 e newline explícito em toda
escrita; nenhuma rede, nenhum LLM; diagnose_main chamado EM PROCESSO (nunca
subprocesso: o sandbox pode negar o named pipe de stdio e transformar RED
real em falso negativo).  Nenhum teste escreve fora de .agwork/2.3/ e cada
caso apaga só os próprios arquivos antes de rodar.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from scripts.diagnose import main as diagnose_main
from src.eval.metrics import (
    article_recall_at_k,
    citation_coverage,
    citation_precision,
    groundedness,
    mrr_at_k,
    ndcg_at_k,
    recall_at_k,
    recall_per_question,
)
from src.eval.records import (
    RecordFileError,
    parse_record,
    read_records,
    to_json_line,
    write_records,
)
from src.eval.run import EvalReport, Pipeline, PipelineResult, run_eval

ROOT = Path(__file__).resolve().parents[2]
WORK = ROOT / ".agwork" / "2.3"
PRODUCTION_GOLD = ROOT / "data" / "eval" / "report_production_gold.json"

OITO_METRICAS: tuple[str, ...] = (
    "recall_at_10",
    "article_recall_at_10",
    "recall_per_question",
    "mrr_at_10",
    "ndcg_at_10",
    "citation_precision",
    "citation_coverage",
    "groundedness",
)

# Chaves de um relatório pré-G3: as 12 métricas do MetricSet + as 9 do EvalReport.
CHAVES_PRE_G3 = frozenset(
    {
        *OITO_METRICAS,
        "abstention_accuracy",
        "emergency_routing",
        "latency_p50_ms",
        "latency_p95_ms",
        "run_id",
        "n_questions",
        "thresholds",
        "failures",
        "threshold_failures",
        "passed",
        "by_category",
        "by_difficulty",
        "by_split",
    }
)


# ------------------------------------------------------------------ host helpers


def workdir(case: str) -> Path:
    """Diretório explícito do caso (nunca tmp_path neste host)."""

    path = WORK / case
    path.mkdir(parents=True, exist_ok=True)
    return path


def case_file(case: str, name: str) -> Path:
    """Caminho de um arquivo do caso, apagando só as cópias antigas dele."""

    path = workdir(case) / name
    for stale in (path, path.with_suffix(".json"), path.with_suffix(".md")):
        stale.unlink(missing_ok=True)
    return path


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def write_jsonl(path: Path, records: Sequence[dict[str, Any]]) -> None:
    linhas = [json.dumps(item, ensure_ascii=False, allow_nan=False) for item in records]
    write_text(path, "".join(f"{linha}\n" for linha in linhas))


def metricas_g3() -> tuple[Callable[..., float], Callable[..., float]]:
    """Import tardio dos dois nomes da E2.3.

    Com os nomes implementados o import é direto; sem eles, cada teste novo
    falha no próprio corpo com ImportError (nunca na coleta, senão a guarda
    G3-05 — que só usa nomes antigos — ficaria vermelha junto).
    """

    from src.eval.metrics import citation_groundedness, gold_citation_share

    return citation_groundedness, gold_citation_share


# --------------------------------------------------------------- fixtures puras


def mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def pergunta(
    qid: str,
    *,
    gold: Sequence[str] = (),
    categoria: str = "prazo",
    dificuldade: str = "alta",
    split: str = "test",
) -> dict[str, Any]:
    """Pergunta sintética no formato que run_eval aceita (EvalQuestion)."""

    return {
        "id": qid,
        "pergunta": f"pergunta sintética {qid}",
        "device_ids": list(gold),
        "categoria": categoria,
        "resposta_esperada": "resposta esperada sintética",
        "fonte": "fixture-e2.3",
        "dificuldade": dificuldade,
        "split": split,
    }


def questions(n: int, *, start: int = 100) -> list[dict[str, Any]]:
    """n perguntas prazo sintéticas, um dispositivo do ouro cada."""

    return [
        pergunta(f"g3-{start + index:03d}", gold=[f"lmp/art{start + index}"]) for index in range(n)
    ]


def nao_respondiveis() -> list[dict[str, Any]]:
    """Emergência e fora-do-corpus na fixture (§3.2).

    Sem elas, emergency_routing/abstention_accuracy zeram e o teste passaria a
    medir a fixture, não a métrica.
    """

    return [
        pergunta("g3-emerg-01", categoria="emergencia"),
        pergunta("g3-emerg-02", categoria="emergencia"),
        pergunta("g3-fora-01", categoria="fora_do_corpus"),
    ]


def resposta_nao_respondivel(item: Mapping[str, Any]) -> PipelineResult:
    if item["categoria"] == "emergencia":
        return PipelineResult(answer="bloco de emergência", latency_ms=120.0, emergency=True)
    return PipelineResult(answer="abstenção segura", latency_ms=90.0, abstained=True)


def pipeline_de(respostas: Mapping[str, PipelineResult]) -> Pipeline:
    def pipeline(item: Mapping[str, Any]) -> PipelineResult:
        return respostas[str(item["id"])]

    return pipeline


def metricas_de(
    gold: Sequence[str],
    retrieved: Sequence[str],
    citacoes: Sequence[str],
    claims_supported: Sequence[bool],
) -> dict[str, float]:
    """As oito métricas por pergunta, com as funções antigas (inalteradas)."""

    return {
        "recall_at_10": recall_at_k(retrieved, gold, 10),
        "article_recall_at_10": article_recall_at_k(retrieved, gold, 10),
        "recall_per_question": recall_per_question(retrieved, gold, 10),
        "mrr_at_10": mrr_at_k(retrieved, gold, 10),
        "ndcg_at_10": ndcg_at_k(retrieved, gold, 10),
        "citation_precision": citation_precision(citacoes, retrieved, gold),
        "citation_coverage": citation_coverage(citacoes, gold),
        "groundedness": groundedness(claims_supported),
    }


def rec_g3(qid: str, **over: Any) -> dict[str, Any]:
    """Registro v1 completo (plano Anexo A), sobrepondo só o que o teste precisa.

    lastro= ausente ⇒ metricas com as 8 chaves do registro antigo;
    lastro=<float> ⇒ 10 chaves, com citation_groundedness fixado no valor
    pedido (o teste mede o caminho de leitura, não o fixture).
    """

    categoria = str(over.pop("categoria", "prazo"))
    gold = list(over.pop("gold", []))
    retrieved = list(over.pop("retrieved", gold))
    citacoes = list(over.pop("citacoes", gold))
    claims_supported = list(over.pop("claims_supported", [True]))
    lastro = over.pop("lastro", None)
    metricas_over = dict(over.pop("metricas_over", {}))
    respondivel = bool(
        over.pop("respondivel", bool(gold) and categoria not in {"emergencia", "fora_do_corpus"})
    )

    metricas: dict[str, float] | None = None
    if respondivel:
        metricas = metricas_de(gold, retrieved, citacoes, claims_supported)
        if lastro is not None:
            metricas["gold_citation_share"] = metricas["citation_coverage"]
            metricas["citation_groundedness"] = float(lastro)
        metricas.update({chave: float(valor) for chave, valor in metricas_over.items()})

    record: dict[str, Any] = {
        "schema": "eval/question/v1",
        "run_id": str(over.pop("run_id", "e23-g3-20261126")),
        "qid": qid,
        "categoria": categoria,
        "dificuldade": str(over.pop("dificuldade", "alta")),
        "split": str(over.pop("split", "test")),
        "gold": gold,
        "espera_abstencao": categoria == "fora_do_corpus",
        "espera_emergencia": categoria == "emergencia",
        "respondivel": respondivel,
        "retrieved": retrieved,
        "gold_ranks": {
            item: (retrieved.index(item) + 1 if item in retrieved else None) for item in gold
        },
        "metricas": metricas,
        "latency_ms": float(over.pop("latency_ms", 100.0)),
        "geracao": {
            "answer": "resposta sintética",
            "citacoes": citacoes,
            "claims": len(claims_supported),
            "claims_supported": claims_supported,
            "abstencao": bool(over.pop("abstencao", categoria == "fora_do_corpus")),
            "emergencia": bool(over.pop("emergencia", categoria == "emergencia")),
        },
        "trace": over.pop("trace", None),
        "judge": over.pop("judge", None),
    }
    if over:
        record.update(over)
    return record


def oraculo_fixture(start: int) -> tuple[list[dict[str, Any]], dict[str, PipelineResult]]:
    """12 respondíveis + 2 emergências + 1 fora-do-corpus (§3.2).

    Cada respondível recupera [folha_do_ouro, artigo_pai] e cita só o artigo
    pai: lastro 1,0 (está no contexto), aderência 0,0 e precisão 0,0 (o artigo
    pai não é o dispositivo do ouro).
    """

    qs = questions(12, start=start)
    respostas: dict[str, PipelineResult] = {}
    for index, item in enumerate(qs):
        folha = f"lmp/art{start + index}/par1"
        artigo = f"lmp/art{start + index}"
        item["device_ids"] = [folha]
        respostas[item["id"]] = PipelineResult(
            retrieved_ids=[folha, artigo],
            answer="resposta que cita o artigo pai",
            latency_ms=100.0,
            citations=[artigo],
            claims_supported=[True],
        )
    for item in nao_respondiveis():
        qs.append(item)
        respostas[item["id"]] = resposta_nao_respondivel(item)
    return qs, respostas


def fixture_p5(*, lastro_quebrado: bool = False) -> list[dict[str, Any]]:
    """Equivalente ao d6 de test_diagnose: recall 0,9 e cita 8/10 do ouro.

    A citação extra (recuperada e fora do ouro) mantém a cobertura em 0,79 e o
    lastro em 1,0; trocá-la por um id ausente quebra só o lastro.
    """

    registros: list[dict[str, Any]] = []
    for index in range(10):
        gold = [f"lmp/art{700 + index * 10 + step}" for step in range(10)]
        extra = f"lmp/art{880 + index}"
        citacoes = gold[:8] + [extra]
        if index == 9:
            citacoes = gold[:7] + [extra]
            if lastro_quebrado:
                # |citado ∩ ouro| continua 7: a cobertura não se move.
                citacoes = gold[:7] + ["lmp/art999999"]
        registros.append(
            rec_g3(f"g3-p5-{index:02d}", gold=gold, retrieved=gold[:9] + [extra], citacoes=citacoes)
        )
    return registros


def fixture_p6(*, lastro_quebrado: bool = False) -> list[dict[str, Any]]:
    """Cobertura exatamente 0,80 (P6/P3 dispara) e judge=None."""

    registros: list[dict[str, Any]] = []
    for index in range(10):
        gold = [f"lmp/art{800 + index * 10 + step}" for step in range(10)]
        extra = f"lmp/art{980 + index}"
        citacoes = gold[:8] + [extra]
        if lastro_quebrado and index == 0:
            citacoes = gold[:8] + ["lmp/art999999"]
        registros.append(
            rec_g3(
                f"g3-p6-{index:02d}",
                gold=gold,
                retrieved=gold[:9] + [extra],
                citacoes=citacoes,
            )
        )
    return registros


# ------------------------------------------------------------ helpers de diagnose


def run_diagnose(jsonl: Path, *, report: Path | None = None) -> dict[str, Any]:
    """scripts.diagnose.main EM PROCESSO (nunca subprocesso)."""

    out = jsonl.with_suffix(".diag.json")
    out.unlink(missing_ok=True)
    argv = [str(jsonl), "--json", str(out)]
    if report is not None:
        argv += ["--report", str(report)]
    code = diagnose_main(argv)
    assert code == 0, f"diagnose retornou {code}"
    return json.loads(out.read_text(encoding="utf-8"))


def evaluated(payload: Mapping[str, Any], padrao: str) -> list[dict[str, Any]]:
    return [item for item in payload.get("avaliadas", []) if item.get("padrao") == padrao]


def only_evaluated(payload: Mapping[str, Any], padrao: str) -> dict[str, Any]:
    found = evaluated(payload, padrao)
    assert len(found) == 1, f"esperava exatamente uma avaliação {padrao}, veio: {found}"
    return found[0]


def conclusions(payload: Mapping[str, Any], padrao: str) -> list[dict[str, Any]]:
    return [item for item in payload.get("conclusoes", []) if item.get("padrao") == padrao]


def only_conclusion(payload: Mapping[str, Any], padrao: str) -> dict[str, Any]:
    found = conclusions(payload, padrao)
    assert len(found) == 1, f"esperava exatamente uma conclusão {padrao}, veio: {found}"
    return found[0]


# ------------------------------------------------------- métricas (G3-01..G3-05)


def test_g3_01_oracle_case_separates_lastro_from_gold() -> None:
    """G3-01: o caso do oráculo tem três vereditos, não um."""

    citation_groundedness, gold_citation_share = metricas_g3()
    citados = ["lmp/art19"]
    contexto = ["lmp/art19/par5", "lmp/art19"]
    ouro = {"lmp/art19/par5"}

    assert citation_groundedness(citados, contexto) == 1.0
    assert gold_citation_share(citados, ouro) == 0.0
    assert citation_precision(citados, contexto, ouro) == 0.0


def test_g3_02_citation_groundedness_penalizes_absent_and_covers_vacuous() -> None:
    """G3-02: lastro puro, com a convenção do vazio declarada (D3)."""

    citation_groundedness, _ = metricas_g3()

    assert citation_groundedness(["a", "z"], ["a", "b"]) == 0.5
    # Vacuosa: sem citação não há citação que violente o lastro.
    assert citation_groundedness([], ["a"]) == 1.0
    # Toda citação fora de um contexto vazio é alucinação.
    assert citation_groundedness(["a"], []) == 0.0


def test_g3_03_citation_groundedness_uses_the_whole_context_not_the_top_k() -> None:
    """G3-03: o contrato é o retrieved completo; um corte em k=10 é falso positivo."""

    citation_groundedness, _ = metricas_g3()
    contexto = [f"lmp/art{rank}" for rank in range(1, 12)]

    assert citation_groundedness(["lmp/art11"], contexto) == 1.0


def test_g3_04_gold_citation_share_is_the_legacy_coverage_formula() -> None:
    """G3-04: gold_citation_share é a fórmula que citation_coverage sempre teve."""

    _, gold_citation_share = metricas_g3()
    casos = [
        (["lmp/art19"], {"lmp/art19/par5", "lmp/art19"}),
        (["a"], {"a", "b"}),
        (["a", "b"], {"a", "b"}),
        (["x"], {"a"}),
    ]

    for citados, ouro in casos:
        assert gold_citation_share(citados, ouro) == pytest.approx(citation_coverage(citados, ouro))
    assert gold_citation_share([], {"a"}) == 0.0


def test_g3_05_citation_precision_still_requires_gold_membership() -> None:
    """G3-05 — GUARDA (não RED): a fórmula antiga não pode virar lastro.

    citation_precision exige recuperado E ouro.  Vermelho aqui significa que a
    métrica antiga foi reinterpretada (risco 9, §6) e a comparabilidade com os
    relatórios de data/eval/*.json morreu.
    """

    assert citation_precision(["x"], ["x"], {"a"}) == 0.0
    assert citation_precision(["a", "x"], ["a", "x"], {"a"}) == 0.5
    assert citation_precision([], ["a"], {"a"}) == 0.0


# --------------------------------------------------------- relatório (G3-06..G3-11)


def test_g3_06_oracle_question_is_grounded_but_off_gold() -> None:
    """G3-06: o oráculo prova lastro (1,0) e falha a aderência (0,0)."""

    path = case_file("g3-06", "last_run.json")
    qs, respostas = oraculo_fixture(start=110)

    report = run_eval(qs, pipeline=pipeline_de(respostas), out_path=path)

    assert report.citation_groundedness == pytest.approx(1.0)
    assert report.gold_citation_share == pytest.approx(0.0)
    assert report.citation_coverage == pytest.approx(0.0)
    assert report.citation_precision == pytest.approx(0.0)
    assert report.emergency_routing == pytest.approx(1.0)
    assert "gold_citation_share=0.0000 < 0.8000" in report.threshold_failures
    assert [f for f in report.threshold_failures if f.startswith("citation_groundedness=")] == []


def test_g3_07_ungrounded_citation_is_the_only_citation_gate_that_fails() -> None:
    """G3-07: mesmo insumo, vereditos opostos — a prova de que são métricas distintas."""

    path = case_file("g3-07", "last_run.json")
    qs = questions(12, start=210)
    respostas: dict[str, PipelineResult] = {}
    for index, item in enumerate(qs):
        gold = item["device_ids"][0]
        # A linha ruim cita o ouro E um dispositivo que não está no contexto.
        citacoes = [gold] if index < 11 else [gold, "lmp/art999999"]
        respostas[item["id"]] = PipelineResult(
            retrieved_ids=[gold],
            answer="resposta com citação",
            latency_ms=100.0,
            citations=citacoes,
            claims_supported=[True],
        )
    for item in nao_respondiveis():
        qs.append(item)
        respostas[item["id"]] = resposta_nao_respondivel(item)

    report = run_eval(qs, pipeline=pipeline_de(respostas), out_path=path)

    # (11 x 1,0 + 0,5) / 12 = 23/24: a precisão passa, o lastro reprova.
    assert report.citation_groundedness == pytest.approx(23 / 24)
    assert report.citation_precision == pytest.approx(23 / 24)
    assert report.gold_citation_share == pytest.approx(1.0)
    assert report.citation_precision >= report.thresholds["citation_precision"]
    assert report.citation_groundedness < report.thresholds["citation_groundedness"]
    assert [f for f in report.threshold_failures if f.startswith("citation_groundedness=")] == [
        "citation_groundedness=0.9583 < 1.0000"
    ]
    assert [f for f in report.threshold_failures if f.startswith("gold_citation_share=")] == []


def test_g3_08_report_keeps_the_legacy_keys_and_values() -> None:
    """G3-08: as 8 métricas legadas, por pergunta e agregadas, batem com o recálculo."""

    path = case_file("g3-08", "last_run.json")
    qs: list[dict[str, Any]] = []
    respostas: dict[str, PipelineResult] = {}
    for index in range(8):
        gold = [f"lmp/art{400 + index * 2}", f"lmp/art{401 + index * 2}"]
        item = pergunta(f"g3-agg-{index:02d}", gold=gold)
        if index < 5:
            retrieved = [gold[0], f"lmp/art{450 + index}", gold[1]]
            retrieved += [f"lmp/art{500 + index * 10 + step}" for step in range(9)]
        else:
            retrieved = [gold[0]] + [f"lmp/art{500 + index * 10 + step}" for step in range(11)]
        if index < 4:
            citacoes = [gold[0], gold[1]]
        elif index < 6:
            citacoes = [gold[0]]
        else:
            citacoes = [gold[0], f"lmp/art{900 + index}"]
        respostas[item["id"]] = PipelineResult(
            retrieved_ids=retrieved,
            answer="resposta sintética",
            latency_ms=100.0 + 10.0 * index,
            citations=citacoes,
            claims_supported=[True, True] if index % 2 == 0 else [True, False],
        )
        qs.append(item)
    for item in nao_respondiveis():
        qs.append(item)
        respostas[item["id"]] = resposta_nao_respondivel(item)

    report = run_eval(qs, pipeline=pipeline_de(respostas), out_path=path)
    payload = json.loads(path.read_text(encoding="utf-8"))

    respondiveis = [item for item in qs if item["categoria"] == "prazo"]
    linhas = [
        metricas_de(
            item["device_ids"],
            respostas[item["id"]].retrieved_ids,
            respostas[item["id"]].citations,
            respostas[item["id"]].claims_supported,
        )
        for item in respondiveis
    ]
    esperado = {nome: mean([linha[nome] for linha in linhas]) for nome in OITO_METRICAS}
    for nome in OITO_METRICAS:
        assert getattr(report, nome) == pytest.approx(esperado[nome]), nome
        assert payload[nome] == pytest.approx(esperado[nome]), nome

    assert CHAVES_PRE_G3 <= set(payload)
    assert payload["gold_citation_share"] == pytest.approx(esperado["citation_coverage"])
    assert payload["citation_coverage"] == pytest.approx(payload["gold_citation_share"])
    assert report.gold_citation_share == pytest.approx(payload["gold_citation_share"])
    assert report.citation_coverage == pytest.approx(payload["citation_coverage"])
    assert report.thresholds["gold_citation_share"] == pytest.approx(0.80)
    assert report.thresholds["citation_groundedness"] == pytest.approx(1.0)
    assert payload["by_category"]["prazo"]["citation_coverage"] == pytest.approx(
        esperado["citation_coverage"]
    )


def test_g3_09_old_report_dict_still_validates() -> None:
    """G3-09: relatório pré-G3 (8 métricas, citation_coverage=0.8166667) revalida."""

    report = EvalReport.model_validate(FIXTURE_PRE_G3)

    assert report.citation_coverage == pytest.approx(0.8166667)
    assert report.gold_citation_share == pytest.approx(0.8166667)
    assert report.citation_groundedness is None  # não medido, nunca 0,0 (D4)
    assert report.n_questions == 20

    dumped = report.model_dump()
    assert dumped["citation_coverage"] == pytest.approx(0.8166667)
    assert dumped["gold_citation_share"] == pytest.approx(0.8166667)
    assert dumped["citation_groundedness"] is None


@pytest.mark.skipif(
    not PRODUCTION_GOLD.exists(),
    reason=(
        "artefato local não versionado (.gitignore:42 ignora "
        "data/eval/report_production_*.json): ausente em clone limpo"
    ),
)
def test_g3_10_production_gold_artifact_roundtrip() -> None:
    """G3-10: o relatório do oráculo (não versionado) ainda valida no modelo novo."""

    payload = json.loads(PRODUCTION_GOLD.read_text(encoding="utf-8"))
    report = EvalReport.model_validate(payload)

    assert report.n_questions == 20
    assert report.citation_precision == pytest.approx(0.9)
    assert report.gold_citation_share == pytest.approx(0.8166666666666667)
    assert report.citation_coverage == pytest.approx(0.8166666666666667)
    assert payload["citation_coverage"] == pytest.approx(report.gold_citation_share)
    assert report.citation_groundedness is None


def test_g3_11_alias_threshold_does_not_duplicate_the_failure() -> None:
    """G3-11: o limiar legado é espelhado e produz UMA falha, com o nome novo."""

    path = case_file("g3-11", "last_run.json")
    qs, respostas = oraculo_fixture(start=310)

    report = run_eval(
        qs,
        pipeline=pipeline_de(respostas),
        thresholds={"citation_coverage": 0.9},
        out_path=path,
    )

    assert report.thresholds["gold_citation_share"] == pytest.approx(0.9)
    assert [f for f in report.threshold_failures if f.startswith("gold_citation_share=")] == [
        "gold_citation_share=0.0000 < 0.9000"
    ]
    assert [f for f in report.threshold_failures if f.startswith("citation_coverage=")] == []


# --------------------------------------------------- gate de citacao (G3.1)


def test_g3_17_gold_citation_share_below_080_still_fails() -> None:
    """G3.1 — GUARDA: o gate de citação continua sendo gold_citation_share.

    citation_precision=1,0 (toda citação é ouro e está no contexto) e a rodada
    ainda reprova porque a cobertura do gabarito é 0,79.  Este teste passa no
    HEAD antigo e no novo: separar o diagnóstico não rebaixa o gate de cobertura.
    """

    path = case_file("g3-17", "last_run.json")
    qs: list[dict[str, Any]] = []
    respostas: dict[str, PipelineResult] = {}
    for index in range(10):
        gold = [f"lmp/art{700 + index * 20 + step}" for step in range(10)]
        citacoes = gold[:8] if index < 9 else gold[:7]
        item = pergunta(f"g3-gcs-{index:02d}", gold=gold)
        qs.append(item)
        respostas[item["id"]] = PipelineResult(
            retrieved_ids=gold,
            answer="resposta completa",
            latency_ms=100.0,
            citations=citacoes,
            claims_supported=[True],
        )
    for item in nao_respondiveis():
        qs.append(item)
        respostas[item["id"]] = resposta_nao_respondivel(item)

    report = run_eval(qs, pipeline=pipeline_de(respostas), out_path=path)

    assert report.gold_citation_share == pytest.approx(0.79)
    assert report.citation_precision == pytest.approx(1.0)
    assert report.citation_groundedness == pytest.approx(1.0)
    assert report.threshold_failures == ["gold_citation_share=0.7900 < 0.8000"]
    assert report.passed is False
    assert [f for f in report.threshold_failures if f.startswith("citation_precision=")] == []


# ----------------------------------------------------------- registro (G3-12..G3-13)


def test_g3_12_record_v1_reads_without_the_new_fields() -> None:
    """G3-12: registro v1 de 8 chaves continua legível; ausente = não medido."""

    antigo = rec_g3(
        "g3-v1-antigo",
        gold=["lmp/art700"],
        retrieved=["lmp/art700"],
        citacoes=["lmp/art700"],
    )
    assert len(antigo["metricas"]) == 8

    record = parse_record(antigo)

    assert record.metricas is not None
    assert record.metricas.citation_groundedness is None
    assert record.metricas.gold_citation_share is None
    assert record.metricas.citation_coverage == pytest.approx(1.0)
    linha = json.loads(to_json_line(record))
    assert linha["schema"] == "eval/question/v1"
    assert linha["metricas"]["citation_coverage"] == pytest.approx(1.0)


def test_g3_13_new_record_writes_both_names_and_refuses_divergence() -> None:
    """G3-13: os dois nomes não podem divergir; o registro válido os grava iguais."""

    divergente = rec_g3(
        "g3-divergente",
        gold=["lmp/art710"],
        retrieved=["lmp/art710"],
        citacoes=["lmp/art710"],
        lastro=1.0,
        metricas_over={"citation_coverage": 0.7, "gold_citation_share": 0.3},
    )
    with pytest.raises(RecordFileError):
        parse_record(divergente)

    gold = [f"lmp/art{720 + index}" for index in range(10)]
    valido = rec_g3("g3-valido", gold=gold, retrieved=gold, citacoes=gold[:7], lastro=1.0)
    path = case_file("g3-13", "records.jsonl")
    write_records(path, [parse_record(valido)])

    lidos = read_records(path)
    assert len(lidos) == 1
    metricas = lidos[0].metricas
    assert metricas is not None
    assert metricas.citation_coverage == pytest.approx(0.7)
    assert metricas.gold_citation_share == pytest.approx(0.7)
    assert metricas.citation_groundedness == pytest.approx(1.0)
    linha = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert linha["metricas"]["gold_citation_share"] == pytest.approx(0.7)
    assert linha["metricas"]["citation_groundedness"] == pytest.approx(1.0)


# --------------------------------------------------------- diagnose (G3-14..G3-16)


def test_g3_14_diagnose_p3_lastro_fires_on_a_citation_absent_from_context() -> None:
    """G3-14: registro antigo recalculado, registro novo medido; origem declarada."""

    jsonl = case_file("g3-14", "records.jsonl")

    antigos: list[dict[str, Any]] = []
    for index in range(12):
        gold = [f"lmp/art{300 + index}"]
        citacoes = [gold[0]] if index < 11 else [gold[0], "lmp/art999"]
        antigos.append(
            rec_g3(
                f"g3-lastro-{index:02d}",
                gold=gold,
                retrieved=[gold[0], f"lmp/art{340 + index}"],
                citacoes=citacoes,
            )
        )
    assert all(len(item["metricas"]) == 8 for item in antigos)

    write_jsonl(jsonl, antigos)
    recalculado = run_diagnose(jsonl)

    avaliada = only_evaluated(recalculado, "P3-lastro")
    assert avaliada["disparou"] is True
    assert avaliada["valor"] == pytest.approx(23 / 24, abs=1e-4)
    assert avaliada["limiar"] == pytest.approx(1.0)
    assert avaliada["confianca"] == "alta"
    assert avaliada["n_efetivo"] == 12
    conclusao = only_conclusion(recalculado, "P3-lastro")
    assert conclusao["variante"] == "cita_fora_do_contexto"
    assert conclusao["etapa"] == "metrica"
    assert conclusao["evidencia"]["origem"] == "recalculado"
    assert conclusao["evidencia"]["citation_groundedness"] == pytest.approx(23 / 24, abs=1e-4)
    assert conclusao["evidencia"]["n_com_citacao"] == 12

    medidos: list[dict[str, Any]] = []
    for index in range(12):
        gold = [f"lmp/art{300 + index}"]
        citacoes = [gold[0]]
        if index == 11:
            citacoes = [gold[0], "lmp/art999"]
        medidos.append(
            rec_g3(
                f"g3-lastro-{index:02d}",
                gold=gold,
                retrieved=[gold[0], f"lmp/art{340 + index}"],
                citacoes=citacoes,
                lastro=0.5,
            )
        )

    write_jsonl(jsonl, medidos)
    armazenado = run_diagnose(jsonl)

    assert only_evaluated(armazenado, "P3-lastro")["valor"] == pytest.approx(0.5)
    conclusao = only_conclusion(armazenado, "P3-lastro")
    assert conclusao["evidencia"]["origem"] == "metricas"
    assert conclusao["evidencia"]["citation_groundedness"] == pytest.approx(0.5)


def test_g3_15_diagnose_p5_and_p6_read_both_metrics_without_moving_numbers() -> None:
    """G3-15: P5/P6/P3 sem mover valor nem limiar; a variante só entra quando o lastro cai."""

    jsonl = case_file("g3-15", "records.jsonl")

    write_jsonl(jsonl, fixture_p5())
    base = run_diagnose(jsonl)

    p5 = only_conclusion(base, "P5")
    assert p5.get("variante") is None
    assert p5["evidencia"]["recall_at_10"] == pytest.approx(0.9)
    assert p5["evidencia"]["citation_coverage"] == pytest.approx(0.79)
    assert p5["evidencia"]["gold_citation_share"] == pytest.approx(0.79)
    assert p5["evidencia"]["citation_groundedness"] == pytest.approx(1.0)
    assert p5["evidencia"]["n_com_citacao"] == 10
    assert only_evaluated(base, "P5")["valor"] == pytest.approx(0.79)
    assert only_evaluated(base, "P5")["limiar"] == pytest.approx(0.80)

    write_jsonl(jsonl, fixture_p5(lastro_quebrado=True))
    quebrado = run_diagnose(jsonl)

    p5 = only_conclusion(quebrado, "P5")
    assert p5["variante"] == "lastro_quebrado"
    assert p5["evidencia"]["citation_coverage"] == pytest.approx(0.79)
    assert only_evaluated(quebrado, "P5")["valor"] == pytest.approx(0.79)
    assert only_evaluated(quebrado, "P5")["limiar"] == pytest.approx(0.80)

    write_jsonl(jsonl, fixture_p6())
    intacto = only_conclusion(run_diagnose(jsonl), "P6/P3")
    assert intacto["variante"] == "indeterminado"

    write_jsonl(jsonl, fixture_p6(lastro_quebrado=True))
    p6 = only_conclusion(run_diagnose(jsonl), "P6/P3")
    assert p6["variante"] == "cita_fora_do_contexto"


def test_g3_16_consistency_detects_a_mutated_citation_groundedness() -> None:
    """G3-16: mutação de metricas.citation_groundedness no JSONL tem de aparecer."""

    jsonl = case_file("g3-16", "records.jsonl")
    report_path = case_file("g3-16", "last_run.json")

    qs = questions(12, start=610)
    respostas: dict[str, PipelineResult] = {}
    for index, item in enumerate(qs):
        gold = item["device_ids"][0]
        respostas[item["id"]] = PipelineResult(
            retrieved_ids=[gold, f"lmp/art{9000 + index}"],
            answer="resposta com lastro",
            latency_ms=100.0,
            citations=[gold],
            claims_supported=[True],
        )
    for item in nao_respondiveis():
        qs.append(item)
        respostas[item["id"]] = resposta_nao_respondivel(item)

    run_eval(qs, pipeline=pipeline_de(respostas), out_path=report_path, jsonl_path=jsonl)

    antes = run_diagnose(jsonl, report=report_path)
    assert antes["consistencia"]["ok"] is True
    assert antes["consistencia"]["divergencias"] == []

    mutadas: list[str] = []
    for number, line in enumerate(jsonl.read_text(encoding="utf-8").splitlines()):
        payload = json.loads(line)
        if number == 0:
            payload["metricas"]["citation_groundedness"] = 0.5
        mutadas.append(json.dumps(payload, ensure_ascii=False, allow_nan=False))
    write_text(jsonl, "".join(f"{linha}\n" for linha in mutadas))

    depois = run_diagnose(jsonl, report=report_path)

    assert depois["consistencia"]["ok"] is False
    nomes = [item.get("metrica") for item in depois["consistencia"]["divergencias"]]
    assert "citation_groundedness" in nomes
    assert "gold_citation_share" not in nomes


# ------------------------------------------------------- fixture de relatório pré-G3

FIXTURE_PRE_G3: dict[str, Any] = {
    "recall_at_10": 1.0,
    "article_recall_at_10": 1.0,
    "recall_per_question": 1.0,
    "mrr_at_10": 1.0,
    "ndcg_at_10": 1.0,
    "citation_precision": 0.9,
    "citation_coverage": 0.8166667,
    "groundedness": 0.9,
    "abstention_accuracy": 0.9333333333333333,
    "emergency_routing": 1.0,
    "latency_p50_ms": 0.14720007311552763,
    "latency_p95_ms": 12038.8448999729,
    "run_id": "pre-g3-20261107",
    "n_questions": 20,
    "thresholds": {
        "recall_at_10": 0.85,
        "recall_per_question": 0.70,
        "mrr_at_10": 0.60,
        "ndcg_at_10": 0.70,
        "citation_precision": 0.95,
        "citation_coverage": 0.80,
        "groundedness": 0.95,
        "abstention_accuracy": 0.80,
        "emergency_routing": 1.0,
        "latency_p95_ms": 8000.0,
    },
    "failures": ["q001"],
    "threshold_failures": ["citation_precision=0.9000 < 0.9500"],
    "passed": False,
}
