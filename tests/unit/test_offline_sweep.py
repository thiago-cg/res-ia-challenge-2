"""Testes RED de scripts/offline_sweep.py (item E2.1, T1-T15 do plano §4).

Fase RED: o modulo sob teste ainda nao existe, entao a coleta deste arquivo
falha com ModuleNotFoundError: No module named 'scripts.offline_sweep' (1 erro
de colecao) -- e essa a evidencia de .diag/etapa2/E2.1/red.txt.

Quando o script existir, os 15 testes medem: fusao delegada e ordem de producao
(T1/T2), teto por artigo importado (T5), dedupe por device (T4), regra de nulo
(T3/T10), bootstrap pareado (T6/T7), McNemar exato (T8), tetos por tamanho de
ouro (T9), funil de §3 (T11), exclusividade 31 x 24 (T12), separacao de coortes
(T13), artefato ausente (T14) e determinismo do JSON (T15).

Protocolo do host: sem o diretorio temporario do pytest (negado neste host),
artefatos em .agwork/E2.1/ com Path.mkdir(parents=True, exist_ok=True),
encoding="utf-8" em toda leitura/escrita, nenhuma rede.
data/eval/_pools_150.json e derivado e nao versionado (.gitignore:47): os
testes que medem o artefato real levam o mesmo skipif nominal de
tests/unit/test_sumula_542_rca.py:59-65 -- nunca xfail, porque um numero que
nao pode ser recalculado e "nao medido", nao um teste que passa.

Fixtures sinteticas dos testes 1-10 ficam em memoria; o disco so recebe a saida
do CLI (T11-T13 executam o script uma vez sobre o artefato real; T14/T15
escrevem apenas arquivos de trabalho em .agwork/E2.1/).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import scripts.offline_sweep as offline_sweep
from scripts.offline_sweep import (
    SEED,
    ceilings,
    dedupe_by_device,
    evaluate,
    fuse,
    main,
    mcnemar_exact,
    select,
    threshold_is_reachable,
)

from src.contracts import RetrievedDevice
from src.retrieve.expand import dedupe_by_artigo
from src.retrieve.hybrid import DEFAULT_LEXICAL_WEIGHT, DEFAULT_RRF_K
from src.retrieve.hybrid import rrf as hybrid_rrf

ROOT = Path(__file__).resolve().parents[2]
POOLS = ROOT / "data" / "eval" / "_pools_150.json"
QUESTIONS = ROOT / "data" / "eval" / "questions_150.jsonl"
WORK = ROOT / ".agwork" / "E2.1"

#: Resamples do CLI nos testes de artefato: mantem T11-T15 baratos e continua
#: deterministico (o valor padrao do script e 10.000 e nao cabe num teste).
B_TESTE = 20
COORTES = frozenset({"cut_test40", "answerable110"})

requer_pools = pytest.mark.skipif(
    not POOLS.is_file(),
    reason=(
        "data/eval/_pools_150.json e derivado e nao versionado (.gitignore:47); "
        "sem ele o funil, a exclusividade e a saida do sweep nao podem ser recalculados"
    ),
)


# --------------------------------------------------------------------------- #
# Fixtures sinteticas (formato de data/eval/_pools_150.json)
# --------------------------------------------------------------------------- #


def _leg(start: int, size: int = 50) -> list[list[Any]]:
    """Lista de pool no formato do artefato: [device_id, norm_version_id]."""

    return [[f"lmp/art{index:03d}/par1", 1] for index in range(start, start + size)]


def _pool(
    dense: list[list[Any]],
    fts: list[list[Any]],
    *,
    gold: list[str] | None = None,
) -> dict[str, Any]:
    """Pool de uma pergunta: as 4 listas (raw/expanded x dense/fts) e o ouro."""

    return {
        "pergunta": "pergunta sintetica da E2.1",
        "gold": list(gold or []),
        "raw": {"dense": [list(item) for item in dense], "fts": [list(item) for item in fts]},
        "expanded": {"dense": [list(item) for item in dense], "fts": [list(item) for item in fts]},
    }


def _retrieved(rows: list[tuple[str, int, float]]) -> list[RetrievedDevice]:
    """RetrievedDevice na ordem dada; o score serve so ao desempate do teto."""

    return [
        RetrievedDevice(
            device_id=device_id,
            norm_version_id=version,
            score=score,
            source="dense",
            texto_literal="",
            citacao="",
        )
        for device_id, version, score in rows
    ]


# --------------------------------------------------------------------------- #
# Leitura tolerante do registro de metricas
#
# O plano escreve as metricas de duas formas: "recall@k" (§6.4) e
# {"recall": {"10": ...}} (§6.6).  O teste exige o VALOR e a regra de nulo, nao
# o formato da chave -- por isso os helpers abaixo normalizam as duas.
# --------------------------------------------------------------------------- #

_FAMILIAS = frozenset({"recall", "complete", "mrr", "ndcg"})


def _leaves(node: Any, path: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], Any]]:
    if isinstance(node, dict):
        found: list[tuple[tuple[str, ...], Any]] = []
        for key, value in node.items():
            found.extend(_leaves(value, (*path, str(key))))
        return found
    return [(path, node)]


def _tokens(path: tuple[str, ...]) -> set[str]:
    tokens: set[str] = set()
    for part in path:
        tokens.update(piece for piece in part.replace("@", "_").split("_") if piece)
    return tokens


def _metric_map(record: Any) -> dict[tuple[str, str], Any]:
    """(familia, k) -> valor declarado; aceita as duas formas de chave do plano."""

    node = record.get("metrics", record) if isinstance(record, dict) else record
    metrics: dict[tuple[str, str], Any] = {}
    for path, value in _leaves(node):
        tokens = _tokens(path)
        families = tokens & _FAMILIAS
        numerics = [token for token in tokens if token.isdigit()]
        if len(families) == 1 and len(numerics) == 1 and not ({"article", "precision"} & tokens):
            if value is None or (isinstance(value, float) and not isinstance(value, bool)):
                metrics[(next(iter(families)), numerics[0])] = value
    return metrics


def _metric(record: Any, family: str, k: int) -> Any:
    metrics = _metric_map(record)
    key = (family, str(k))
    assert key in metrics, f"{family}@{k} ausente do registro de metricas: {sorted(metrics)}"
    return metrics[key]


def _metric_value(node: Any, family: str, k: int) -> float:
    """Valor numerico de familia@k em um no aninhado (funil, por exemplo)."""

    wanted = {family, str(k)}
    matches = [
        (path, value)
        for path, value in _leaves(node)
        if wanted <= _tokens(path)
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
        and not ({"article", "precision", "loss"} & _tokens(path))
    ]
    values = {float(value) for _path, value in matches}
    assert len(values) == 1, f"esperava um unico {family}@{k} numerico, achei {matches!r}"
    return values.pop()


def _ceiling_value(ceil: Any, family: str, k: int, size: int) -> float:
    """Teto de familia@k para o tamanho de ouro size (§6.6: por 1/2/3)."""

    wanted = {family, str(k), str(size)}
    matches = [
        (path, value)
        for path, value in _leaves(ceil)
        if wanted <= _tokens(path)
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
        and not ({"mean", "max"} & _tokens(path))
    ]
    values = {float(value) for _path, value in matches}
    assert len(values) == 1, (
        f"esperava um unico teto de {family}@{k} para |ouro|={size}, achei {matches!r}"
    )
    return values.pop()


def _cli_args(out: Path) -> list[str]:
    return [
        "--pools",
        str(POOLS),
        "--questions",
        str(QUESTIONS),
        "--out",
        str(out),
        "--seed",
        str(SEED),
        "--bootstrap",
        str(B_TESTE),
    ]


@pytest.fixture(scope="module")
def payload_sweep() -> tuple[dict[str, Any], Path]:
    """Executa o CLI uma vez sobre o artefato real e devolve (JSON, caminho)."""

    WORK.mkdir(parents=True, exist_ok=True)
    out = WORK / "sweep.json"
    out.unlink(missing_ok=True)
    code = main(_cli_args(out))
    assert code == 0, f"offline_sweep.main devolveu {code} (esperado 0)"
    assert out.is_file(), "o CLI nao escreveu o JSON bruto"
    return json.loads(out.read_text(encoding="utf-8")), out


# --------------------------------------------------------------------------- #
# T1-T10: funcoes puras, fixtures em memoria
# --------------------------------------------------------------------------- #


def test_fusao_ordena_como_producao() -> None:
    """T1: select(depth=50, cap=None) entrega a ordem de rrf([denso, fts], k=60).

    As listas sao sinteticas (50 itens cada, 25 chaves em comum) e a expectativa
    NAO e reimplementada: vem de src.retrieve.hybrid.rrf, a mesma funcao que a
    producao usa.  cap=None e a leitura do §4 T1: sem teto.
    """

    dense = _leg(1)
    fts = _leg(26)
    pool = _pool(dense, fts)

    fused = fuse(pool, variant="expanded", lexical_weight=DEFAULT_LEXICAL_WEIGHT)
    selection = select(fused, depth=50, cap=None, order="production")

    expected = hybrid_rrf(
        [
            [(device_id, version) for device_id, version in dense],
            [(device_id, version) for device_id, version in fts],
        ],
        k=DEFAULT_RRF_K,
        weights=[1.0, DEFAULT_LEXICAL_WEIGHT],
    )
    assert [item.device_id for item in selection.devices] == [
        device_id for (device_id, _version), _score in expected[:50]
    ]
    assert [item.norm_version_id for item in selection.devices] == [
        version for (_device_id, version), _score in expected[:50]
    ]
    assert selection.null_reason is None
    assert selection.realized == 50

    # Empate preserva a ordem de primeira aparicao (sort estavel, sem reordenar
    # por score nem por device_id dentro do empate).
    tied = _retrieved(
        [
            ("lmp/art901/par1", 1, 0.9),
            ("lmp/art902/par1", 1, 0.8),
            ("lmp/art903/par1", 1, 0.8),
        ]
    )
    tie = select(tied, depth=3, cap=None, order="production")
    assert [item.device_id for item in tie.devices] == [
        "lmp/art901/par1",
        "lmp/art902/par1",
        "lmp/art903/par1",
    ], "empate tem de preservar a ordem de primeira aparicao"


def test_fusao_delega_para_hybrid_search(monkeypatch: pytest.MonkeyPatch) -> None:
    """T2: monkeypatch de offline_sweep.hybrid_search tem de ser propagado.

    Se o script reimplementasse RRF/fusao em vez de chamar a producao, o
    sentinela nunca dispararia.  A segunda assercao fixa o AC6: rrf tambem vem
    de src.retrieve.hybrid (nenhuma formula local).
    """

    class SentinelError(RuntimeError):
        pass

    def boom(*args: Any, **kwargs: Any) -> None:
        raise SentinelError("offline_sweep chamou hybrid_search")

    monkeypatch.setattr(offline_sweep, "hybrid_search", boom)
    pool = _pool([["lmp/art1", 1]], [["lmp/art1", 1]])

    with pytest.raises(SentinelError):
        fuse(pool, variant="expanded", lexical_weight=DEFAULT_LEXICAL_WEIGHT)

    assert offline_sweep.rrf is hybrid_rrf, (
        "o script tem de importar rrf de src.retrieve.hybrid; formula local de RRF nao e delegacao"
    )


def test_profundidade_maior_que_o_pool_vira_null() -> None:
    """T3: pool curto (12 pares) com depth=20 e null com motivo, nunca 0.0.

    A regra de nulo do §6.3 vale tres casos com tres motivos: pool_short e o
    unico que este teste exercita -- a config pedida nao existe.  n_used e lido
    como "metricas com numero": tem de ser 0.  O JSON serializa null, nunca 0.0.
    """

    dense = _leg(1, size=12)
    pool = _pool(dense, dense, gold=["lmp/art003/par1"])

    fused = fuse(pool, variant="expanded", lexical_weight=0.0)
    assert len(fused) == 12

    selection = select(fused, depth=20, cap=None, order="production")
    assert selection.null_reason == "pool_short"
    assert selection.realized == 12

    record = evaluate(selection, ["lmp/art003/par1"], 20)
    metrics = _metric_map(record)
    assert sum(1 for value in metrics.values() if value is not None) == 0, (
        "pool curto nao produz metrica: n_used == 0, nem media parcial nem 0.0"
    )
    payload = json.dumps(record, ensure_ascii=False, allow_nan=False)
    assert "pool_short" in payload, "o motivo tem de acompanhar o nulo"
    assert "0.0" not in payload, "0.0 no JSON fabricaria a metrica que nao existe"


def test_dedupe_por_device_preserva_melhor_rank() -> None:
    """T4: device com 2 versoes colapsa na primeira ocorrencia (melhor posto).

    X aparece no rank 3 (versao 1) e no rank 7 (versao 2): sobrevive o rank 3,
    a ordem e estavel, X conta uma vez e collapsed == 1.  Sao 11 candidatos
    para que, mesmo depois do colapso, a lista nao fique mais curta que
    depth=10 (lista curta por teto/colapso nao e null, §6.3 item 5).  O mrr@10
    prova o posto (1/3) e o recall@10 prova que o ouro nao foi duplicado.
    """

    fused = _retrieved(
        [
            ("lmp/art001/par1", 1, 9.0),
            ("lmp/art002/par1", 1, 8.0),
            ("lmp/art003/par1", 1, 7.0),
            ("lmp/art004/par1", 1, 6.0),
            ("lmp/art005/par1", 1, 5.0),
            ("lmp/art006/par1", 1, 4.0),
            ("lmp/art003/par1", 2, 3.0),
            ("lmp/art007/par1", 1, 2.0),
            ("lmp/art008/par1", 1, 1.0),
            ("lmp/art009/par1", 1, 0.5),
            ("lmp/art010/par1", 1, 0.4),
        ]
    )

    deduped, collapsed = dedupe_by_device(fused)
    assert collapsed == 1
    assert [(item.device_id, item.norm_version_id) for item in deduped] == [
        ("lmp/art001/par1", 1),
        ("lmp/art002/par1", 1),
        ("lmp/art003/par1", 1),
        ("lmp/art004/par1", 1),
        ("lmp/art005/par1", 1),
        ("lmp/art006/par1", 1),
        ("lmp/art007/par1", 1),
        ("lmp/art008/par1", 1),
        ("lmp/art009/par1", 1),
        ("lmp/art010/par1", 1),
    ]

    selection = select(fused, depth=10, cap=None, order="production")
    assert selection.device_collapsed == 1
    assert selection.realized == 10
    assert [item.device_id for item in selection.devices].count("lmp/art003/par1") == 1
    assert selection.devices[2].norm_version_id == 1

    record = evaluate(selection, ["lmp/art003/par1"], 10)
    assert _metric(record, "recall", 10) == pytest.approx(1.0)
    assert _metric(record, "mrr", 10) == pytest.approx(1 / 3)


def test_teto_por_artigo_respeita_ordem_global() -> None:
    """T5: teto por artigo preserva a ordem global e a chave (artigo, versao).

    Fixture minima do §4 T5: A em 1,2 e 4,5 e B em 3, cap=2 -> A1,A2,B3,A4.
    A e o mesmo artigo; o device do slot 4 e a versao 2, e o do slot 5 volta a
    versao 1 -- por isso o grupo (A, v1) tem tres candidatos, perde o ultimo, e
    o grupo (A, v2) sobrevive.  A expectativa nao e reimplementada: vem de
    src.retrieve.expand.dedupe_by_artigo, a funcao que a producao importa.

    Com cap=1 o slot continua na POSICAO do grupo e troca o device pelo mais
    especifico (a folha vence a linha do artigo).
    """

    fused = _retrieved(
        [
            ("lmp/art10/par1", 1, 5.0),
            ("lmp/art10/par2", 1, 4.0),
            ("lmp/art20", 1, 3.0),
            ("lmp/art10/par3", 2, 2.0),
            ("lmp/art10/par4", 1, 1.0),
        ]
    )
    production = dedupe_by_artigo(fused, max_per_article=2)
    selection = select(fused, depth=5, cap=2, order="production")

    assert [item.device_id for item in selection.devices] == [
        "lmp/art10/par1",
        "lmp/art10/par2",
        "lmp/art20",
        "lmp/art10/par3",
    ], "cap=2 remove o 5o item sem reagrupar a lista"
    assert [item.device_id for item in selection.devices] == [
        item.device_id for item in production
    ], "a saida tem de ser identica a de src.retrieve.expand.dedupe_by_artigo"
    assert selection.cap_removed == 1

    single = _retrieved(
        [
            ("lmp/art30", 1, 5.0),
            ("lmp/art30/par1", 1, 2.0),
            ("lmp/art40", 1, 1.0),
        ]
    )
    production_single = dedupe_by_artigo(single, max_per_article=1)
    selection_single = select(single, depth=3, cap=1, order="production")

    assert [item.device_id for item in selection_single.devices] == [
        item.device_id for item in production_single
    ]
    assert selection_single.devices[0].device_id == "lmp/art30/par1", (
        "cap=1 entrega o dispositivo mais especifico do grupo, na posicao do grupo"
    )
    assert selection_single.devices[0].score == pytest.approx(2.0)
    assert selection_single.realized == 2
    assert selection_single.cap_removed == 1


def test_bootstrap_pareado_deterministico() -> None:
    """T6: mesma semente -> mesma saida; diferencas constantes -> IC95 [0.1, 0.1].

    A unidade e a pergunta: o bootstrap reamostra o VETOR DE DIFERENCAS
    pareadas (§6.5), nao as duas medias separadamente.
    """

    a = [0.0, 0.1, 0.2, 0.3, 0.4] * 4
    b = [0.0] * 20
    first = offline_sweep.bootstrap_paired(a, b, seed=SEED, resamples=200)
    second = offline_sweep.bootstrap_paired(a, b, seed=SEED, resamples=200)
    assert first == second, "mesma semente tem de reproduzir a mesma distribuicao"

    constant = offline_sweep.bootstrap_paired([1.0] * 20, [0.9] * 20, seed=SEED, resamples=200)
    assert constant["mean_diff"] == pytest.approx(0.1, abs=1e-12)
    assert [float(value) for value in constant["ci95"]] == pytest.approx([0.1, 0.1], abs=1e-12)
    assert constant["se_paired"] == pytest.approx(0.0, abs=1e-12)


def test_bootstrap_pareado_nao_e_independente() -> None:
    """T7: diferencas nulas por pergunta tem de dar IC95 [0, 0].

    Este e o teste que falha se alguem trocar o bootstrap pareado por dois ICs
    independentes (R11 do plano): um bootstrap independente de A e B, com
    A=[1..5], daria um intervalo largo em torno de 0, nunca [0, 0].

    Leitura registrada: o §4 T7 escreve A=[1..5] e B=[5..1] e afirma
    "diferenca por pergunta = 0 em todas" -- as duas coisas nao coexistem
    (a diferenca seria -4,-2,0,2,4).  A assercao operativa do plano (§6.5 e
    R11) e "diferencas nulas => IC [0,0]", entao as duas coortes sinteticas
    tem valor identico por pergunta.
    """

    a = [1.0, 2.0, 3.0, 4.0, 5.0]
    b = [1.0, 2.0, 3.0, 4.0, 5.0]

    result = offline_sweep.bootstrap_paired(a, b, seed=SEED, resamples=500)

    assert result["mean_diff"] == 0.0
    assert [float(value) for value in result["ci95"]] == [0.0, 0.0]
    assert result["se_paired"] == 0.0


def test_mcnemar_matriz_2x2() -> None:
    """T8: os 5 p bicaudais exatos do §4 e a regra de decisao (§6.5).

    p = min(1, 2 * P(X >= max(b, c)) | n = b + c, p = 1/2), sem correcao de
    continuidade e sem qui-quadrado.  A decisao so e significativa com
    p < 0,05 E b > c: (6,0) e (10,2) significam; (5,0) e (3,3) nao.
    """

    cases = [
        (6, 0, 0.03125),
        (5, 0, 0.0625),
        (3, 3, 1.0),
        (0, 0, 1.0),
        (10, 2, 0.03857),
    ]
    for b, c, expected in cases:
        result = mcnemar_exact(b, c)
        assert round(float(result["p_exact"]), 5) == expected, (b, c, result)

    significant = {mcnemar_exact(6, 0)["decision"], mcnemar_exact(10, 2)["decision"]}
    not_significant = {mcnemar_exact(5, 0)["decision"], mcnemar_exact(3, 3)["decision"]}
    assert len(significant) == 1, significant
    assert len(not_significant) == 1, not_significant
    assert significant.isdisjoint(not_significant), (
        "decisao so com p < 0,05 e b > c; (5,0) tem p=0,0625 e (3,3) tem b == c"
    )
    assert mcnemar_exact(0, 0)["decision"], "b + c == 0 tem de declarar um veredito, nao sumir"


def test_tetos_por_pergunta_reprovam_limiar_impossivel() -> None:
    """T9: com 33x1, 55x2 e 22x3 ouros, P@5 tem maximo 0,60 e media 0,38.

    Os tetos sao por tamanho de ouro (§6.6/AC12): |ouro|=1 -> 0,2; 2 -> 0,4;
    3 -> 0,6.  A media 0,38 e derivada dos valores que a propria funcao
    devolve, nao digitada: (33*0,2 + 55*0,4 + 22*0,6) / 110.  Por isso
    precision@5 = 0,70 e impossivel e recall@10 = 0,85 e alcancavel.
    """

    ceil = ceilings([1] * 33 + [2] * 55 + [3] * 22)

    by_size = {size: _ceiling_value(ceil, "precision", 5, size) for size in (1, 2, 3)}
    assert by_size[1] == pytest.approx(0.2)
    assert by_size[2] == pytest.approx(0.4)
    assert by_size[3] == pytest.approx(0.6)
    assert max(by_size.values()) == pytest.approx(0.60)
    media = (33 * by_size[1] + 55 * by_size[2] + 22 * by_size[3]) / 110
    assert media == pytest.approx(0.38)

    reachable, reason = threshold_is_reachable(0.70, "precision@5", ceil)
    assert reachable is False, "0,70 acima do teto maximo 0,60 nao pode ser alcancavel"
    assert "§2" in reason, f"o motivo tem de citar a secao do plano, veio: {reason!r}"

    assert threshold_is_reachable(0.60, "precision@5", ceil)[0] is True
    assert threshold_is_reachable(0.85, "recall@10", ceil)[0] is True


def test_recall_alem_da_profundidade_e_null() -> None:
    """T10: depth=10 -> recall@20 e @50 sao null com motivo; @1/@5/@10 tem numero.

    k > depth nao e zero: e "nao medido" (§6.3, scripts/diagnose.py:9-11).  O
    registro tem de declarar os dois nulos (motivo k_gt_depth) e os tres
    numeros, e nao pode fabricar 0.0 para os postos que o run nao tem.
    """

    rows = _leg(1, size=50)
    pool = _pool(rows, rows, gold=["lmp/art003/par1"])

    fused = fuse(pool, variant="expanded", lexical_weight=0.0)
    selection = select(fused, depth=10, cap=None, order="production")
    assert selection.null_reason is None
    assert selection.realized == 10

    record = evaluate(selection, ["lmp/art003/par1"], 10)

    assert _metric(record, "recall", 20) is None
    assert _metric(record, "recall", 50) is None
    assert _metric(record, "recall", 1) == pytest.approx(0.0)
    assert _metric(record, "recall", 5) == pytest.approx(1.0)
    assert _metric(record, "recall", 10) == pytest.approx(1.0)

    recall = {k: value for (family, k), value in _metric_map(record).items() if family == "recall"}
    assert sum(1 for value in recall.values() if value is None) == 2
    assert sum(1 for value in recall.values() if value is not None) == 3
    assert "k_gt_depth" in json.dumps(record, ensure_ascii=False), (
        "os dois nulos precisam de motivo nomeado, nao de 0.0"
    )


# --------------------------------------------------------------------------- #
# T11-T15: medem o artefato real (skipif nominal, nunca xfail)
# --------------------------------------------------------------------------- #


@requer_pools
def test_funil_bate_com_a_secao_3(payload_sweep: tuple[dict[str, Any], Path]) -> None:
    """T11: corte 35, denso expandido sem teto, fecha as 4 linhas do §3.

    R@50 0,9000 · R@20 0,8857 · R@10 0,8476 · completo@10 0,7714, todos no
    bloco pool do funil (§6.6).  Nenhuma medida de outro braco entra aqui.
    """

    payload, _out = payload_sweep
    assert payload["cohorts"]["cut_test40"]["n_answerable"] == 35

    pool = payload["funnel"]["cut_test40"]["pool"]
    assert _metric_value(pool, "recall", 50) == pytest.approx(0.9000, abs=1e-4)
    assert _metric_value(pool, "recall", 20) == pytest.approx(0.8857, abs=1e-4)
    assert _metric_value(pool, "recall", 10) == pytest.approx(0.8476, abs=1e-4)
    assert _metric_value(pool, "complete", 10) == pytest.approx(0.7714, abs=1e-4)


@requer_pools
def test_exclusividade_reconcilia_31_e_24(payload_sweep: tuple[dict[str, Any], Path]) -> None:
    """T12: 31 = raw/corte/dispositivo-ouro; 24 = expanded/corte/dispositivo-ouro.

    A estrutura declara coorte (chave), variante (chave), unidade
    (gold_cell_device) e dedupe (device_id_por_pergunta).  O FTS e exclusivo em
    ZERO nas duas variantes do corte -- e o que sustenta o P15 do §2.5.
    Registro: o §6.6 nao expoe qid para fts_only; a contagem e o que o teste
    fixa (§2.5).
    """

    payload, _out = payload_sweep
    exclusivity = payload["exclusivity"]
    assert set(exclusivity) == COORTES

    corte = exclusivity["cut_test40"]
    assert set(corte) == {"raw", "expanded"}, "a variante tem de ser declarada, nao suposta"
    assert corte["raw"]["dense_only"] == 31
    assert corte["expanded"]["dense_only"] == 24
    for variant in ("raw", "expanded"):
        assert corte[variant]["fts_only"] == 0
        assert corte[variant]["unit"] == "gold_cell_device"
        assert corte[variant]["dedupe"] == "device_id_por_pergunta"


@requer_pools
def test_coortes_nao_se_misturam(payload_sweep: tuple[dict[str, Any], Path]) -> None:
    """T13: as duas coortes existem separadas e nenhuma agregacao perde o rotulo.

    Nas 110 (expanded): FTS exclusivo = 1, 16 perguntas com ouro ausente e 4
    sem nenhum ouro (q032, q036, q038, q039).  No corte (expanded): 4 com ouro
    ausente e 3 sem nenhum (q032, q036, q038).  Toda linha de sweep, comparison,
    mcnemar, funil e exclusividade carrega cohort em uma das duas.
    """

    payload, _out = payload_sweep

    cohorts = payload["cohorts"]
    assert {name: (row["n_rows"], row["n_answerable"]) for name, row in cohorts.items()} == {
        "cut_test40": (40, 35),
        "answerable110": (110, 110),
    }

    exclusivity = payload["exclusivity"]
    a110 = exclusivity["answerable110"]["expanded"]
    assert a110["fts_only"] == 1, "nas 110 o FTS acha 1 ouro exclusivo (q113)"
    assert a110["any_gold_missing"] == 16
    assert set(a110["no_gold_at_all"]) == {"q032", "q036", "q038", "q039"}

    corte = exclusivity["cut_test40"]["expanded"]
    assert corte["any_gold_missing"] == 4
    assert set(corte["no_gold_at_all"]) == {"q032", "q036", "q038"}

    for record in payload["sweep"]:
        assert record["cohort"] in COORTES
    for record in payload["comparisons"]:
        assert record["cohort"] in COORTES
    for record in payload["mcnemar"]:
        assert record["cohort"] in COORTES
    assert set(payload["funnel"]) == COORTES


def test_pools_ausente_falha_com_mensagem(capsys: pytest.CaptureFixture[str]) -> None:
    """T14: artefato ausente e exit 2 com o caminho, .gitignore:47 e o gerador.

    Nao e resultado, e falha de entrada (§6.7): nenhum JSON parcial pode ser
    escrito.  A mensagem cita o caminho completo, a linha do .gitignore e o
    comando que gera o pool (scripts/sweep_retrieval.py --pools-cache).
    """

    WORK.mkdir(parents=True, exist_ok=True)
    missing = WORK / "nao-existe.json"
    out = WORK / "nao-deve-existir.json"
    missing.unlink(missing_ok=True)
    out.unlink(missing_ok=True)

    code = main(["--pools", str(missing), "--questions", str(QUESTIONS), "--out", str(out)])
    captured = capsys.readouterr()
    message = (captured.out + captured.err).replace("\\", "/")

    assert code == 2, "entrada ausente e falha (2), nunca resultado"
    assert str(missing).replace("\\", "/") in message, f"caminho completo ausente: {message!r}"
    assert ".gitignore:47" in message, f"a mensagem tem de citar .gitignore:47: {message!r}"
    assert "scripts/sweep_retrieval.py" in message and "--pools-cache" in message, (
        f"a mensagem tem de indicar o gerador do pool: {message!r}"
    )
    assert not out.exists(), "nenhum JSON parcial pode sobreviver a uma entrada invalida"


@requer_pools
def test_saida_deterministica(payload_sweep: tuple[dict[str, Any], Path]) -> None:
    """T15: duas execucoes sobre as mesmas entradas produzem bytes identicos.

    generated_at e o mtime do pool (§6.6), nao o relogio: nada de horario,
    ordem de dict instavel ou hash aleatorio no JSON.  A primeira execucao e a
    do fixture; esta e a segunda.
    """

    _payload, first = payload_sweep
    second = WORK / "sweep-repetido.json"
    second.unlink(missing_ok=True)

    code = main(_cli_args(second))

    assert code == 0
    assert second.is_file(), "a segunda execucao nao escreveu o JSON"
    assert first.read_bytes() == second.read_bytes(), (
        "duas execucoes sobre as mesmas entradas tem de ser byte a byte identicas"
    )
