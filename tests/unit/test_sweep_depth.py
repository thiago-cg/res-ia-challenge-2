"""E5.1b: o instrumento que mede a profundidade no caminho de produção.

O script não é executado aqui (ele varre as 150 perguntas contra o índice real).  O que
se prova é a estatística: McNemar exato conhecido, a comparação pareada (delta, IC e
contagem de ganhos/perdas) e o agregado ignorando perguntas não respondíveis.
"""

from __future__ import annotations

from scripts.sweep_depth import agregado, comparar, mcnemar


def row(
    qid: str,
    *,
    gold: list[str] | None = None,
    retrieved: list[str] | None = None,
    categoria: str = "prazo",
) -> dict:
    return {
        "qid": qid,
        "categoria": categoria,
        "gold": gold if gold is not None else ["g"],
        "retrieved": retrieved if retrieved is not None else ["g"],
        "pool_dense": ["g"],
        "pool_fused": ["g"],
        "latency_ms": 100.0,
    }


def test_mcnemar_exato_tem_os_valores_conhecidos() -> None:
    # 5 ganhos e 0 perdas: 2 * C(5,0) / 2^5 = 0,0625 — o número do sweep da Etapa 4.
    assert mcnemar(0, 5) == 0.0625
    assert mcnemar(0, 0) == 1.0
    # Simétrico: o lado minoritário é o que conta.
    assert mcnemar(5, 0) == 0.0625


def test_comparar_conta_ganhos_e_perdas_por_pergunta() -> None:
    base = [row(f"q{i}", retrieved=[]) for i in range(5)]
    novo = [row(f"q{i}", retrieved=["g"]) for i in range(5)]

    resultado = comparar(base, novo)

    assert resultado["n"] == 5
    assert resultado["delta"] == 1.0
    assert resultado["ganhou"] == 5
    assert resultado["perdeu"] == 0
    assert resultado["p_mcnemar"] == 0.0625
    # Com diferença constante, o IC é degenerado no valor da diferença.
    assert resultado["ic95"] == [1.0, 1.0]


def test_comparar_ignora_nao_respondiveis_e_gold_vazio() -> None:
    base = [
        row("q1", retrieved=[]),
        row("q2", retrieved=[], categoria="emergencia"),
        row("q3", retrieved=[], gold=[]),
    ]
    novo = [
        row("q1", retrieved=["g"]),
        row("q2", retrieved=["g"], categoria="emergencia"),
        row("q3", retrieved=["g"], gold=[]),
    ]

    resultado = comparar(base, novo)

    assert resultado["n"] == 1  # só q1 é respondível
    assert resultado["delta"] == 1.0


def test_agregado_separa_respondiveis_e_recorta_por_categoria() -> None:
    rows = [
        row("q1", retrieved=["g"]),
        row("q2", retrieved=[], categoria="servicos"),
        row("q3", retrieved=["g"], categoria="emergencia"),
    ]

    resultado = agregado(200, rows)

    assert resultado["depth"] == 200
    assert resultado["respondiveis"] == 2
    assert resultado["recall_at_10"] == 0.5
    assert resultado["por_categoria"]["prazo"]["n"] == 1
    assert resultado["por_categoria"]["servicos"]["recall_at_10"] == 0.0
    assert "emergencia" not in resultado["por_categoria"]
