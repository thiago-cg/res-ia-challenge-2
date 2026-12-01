"""E5.1: profundidade de busca como configuração de produção.

O default de ``Settings.search_depth`` é o braço medido, não um chute: sweep
ao vivo (índice real, 55 perguntas respondíveis do split test, teto por artigo
3) dá recall@10 0,6818 em depth 200 contra 0,6273 em 50 (+5,45 pp; IC95
[+0,91; +10,91]; 5 ganhos, 0 perdas; McNemar p=0,0625).  Evidência em
``.diag/etapa5/e51/brief.md`` e ``docs/reviews/etapa4-sistema-vivo.md``.

O que estes testes provam: o default do setting, a rejeição de profundidade
não positiva, que o serviço entrega o setting a cada perna e que
``hybrid_search(per_search_limit=N)`` corta as duas pernas em N sem cortar o
caminho ``target``.  O que NÃO provam: ganho de recall ao vivo — isso exige o
índice real e o sweep.
"""

from __future__ import annotations

import inspect
from collections.abc import Sequence
from datetime import date
from typing import Any

import pytest
from pydantic import ValidationError

from src.config import Settings
from src.contracts import QueryFacts, QueryPlan
from src.retrieve.hybrid import PER_SEARCH_LIMIT, TARGET_BM25_LIMIT, hybrid_search
from src.services.retrieval import DepsRecuperacao, recuperar

MENSAGEM = "qual o prazo da medida protetiva de urgencia?"


def make_plan(*subperguntas: str) -> QueryPlan:
    return QueryPlan(
        fatos=QueryFacts(
            relacao="desconhecido",
            tipo_violencia=[],
            urgencia="desconhecida",
            data_fato=None,
            uf=None,
        ),
        consulta_juridica=subperguntas[0] if subperguntas else "",
        subperguntas=list(subperguntas) or ["pergunta"],
    )


def hit(device_id: str, version: int = 1, score: float = 1.0) -> dict[str, Any]:
    return {"device_id": device_id, "norm_version_id": version, "score": score}


def row(device_id: str) -> dict[str, Any]:
    return {
        "device_id": device_id,
        "norm_version_id": 1,
        "texto_literal": f"Texto literal de {device_id}.",
        "contexto": f"Contexto de {device_id}.",
        "citacao": f"Citacao de {device_id}.",
        "vigencia_status": "vigente",
    }


class FakeSearcher:
    """Registra o `limit` recebido e ignora-o: devolve tudo, como um searcher mau."""

    def __init__(self, results: dict[str, list[Any]] | None = None) -> None:
        self.results = results or {}
        self.calls: list[tuple[str, int, date | None]] = []

    def search(self, query: str, limit: int, data_fato: date | None = None) -> list[Any]:
        self.calls.append((query, limit, data_fato))
        return list(self.results.get(query, []))


class FakeRepo:
    """Só get_device_version: sem lookup, a expansão degrada para a lista original."""

    def __init__(self, rows: Sequence[dict[str, Any]] = ()) -> None:
        self.rows = {(item["device_id"], item["norm_version_id"]): item for item in rows}

    def get_device_version(self, device_id: str, norm_version_id: int) -> Any | None:
        return self.rows.get((device_id, norm_version_id))


class Coletor:
    def __init__(self) -> None:
        self.chamadas: list[tuple[str, tuple[str, ...]]] = []

    def __call__(self, fonte: str, ids: Sequence[str]) -> None:
        self.chamadas.append((fonte, tuple(ids)))

    def por_fonte(self) -> dict[str, tuple[str, ...]]:
        acumulado: dict[str, list[str]] = {}
        for fonte, ids in self.chamadas:
            acumulado.setdefault(fonte, []).extend(ids)
        return {fonte: tuple(ids) for fonte, ids in acumulado.items()}


def settings_default() -> Settings:
    return Settings(_env_file=None, query_expansion=False)


# ---------------------------------------------------------------------------
# O setting: default medido e validação.
# ---------------------------------------------------------------------------


def test_search_depth_default_e_o_braco_medido() -> None:
    # 200 = braço de maior recall@10 no sweep ao vivo; ver o docstring do módulo.
    assert settings_default().search_depth == 200


@pytest.mark.parametrize("invalido", [0, -1])
def test_search_depth_rejeita_nao_positivo(invalido: int) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, search_depth=invalido)


# ---------------------------------------------------------------------------
# O serviço de produção entrega a profundidade às duas pernas.
# ---------------------------------------------------------------------------


def _recuperar_com(settings: Settings) -> tuple[Any, FakeSearcher, FakeSearcher]:
    dense = FakeSearcher({MENSAGEM: [hit("d1")]})
    fts = FakeSearcher({MENSAGEM: [hit("f1")]})
    deps = DepsRecuperacao(
        repo=FakeRepo([row("d1"), row("f1")]),
        settings=settings,
        dense=dense,
        fts=fts,
    )
    return recuperar(MENSAGEM, None, deps), dense, fts


def test_servico_entrega_o_default_de_producao_as_pernas() -> None:
    rec, dense, fts = _recuperar_com(settings_default())

    assert rec.abstencao is None
    assert [call[1] for call in dense.calls] == [200]
    assert [call[1] for call in fts.calls] == [200]


def test_servico_entrega_search_depth_configurado_as_pernas() -> None:
    configurado = Settings(_env_file=None, query_expansion=False, search_depth=137)

    rec, dense, fts = _recuperar_com(configurado)

    assert rec.abstencao is None
    assert [call[1] for call in dense.calls] == [137]
    assert [call[1] for call in fts.calls] == [137]


# ---------------------------------------------------------------------------
# hybrid_search: per_search_limit corta cada perna, e a fusão vê N por perna.
# ---------------------------------------------------------------------------


def test_hybrid_search_trunca_as_duas_pernas_em_per_search_limit() -> None:
    dense = FakeSearcher({MENSAGEM: [hit(f"d{index}") for index in range(10)]})
    fts = FakeSearcher({MENSAGEM: [hit(f"f{index}") for index in range(10)]})
    coletor = Coletor()

    result = hybrid_search(
        make_plan(MENSAGEM),
        dense=dense,
        fts=fts,
        per_search_limit=3,
        coleta=coletor,
    )

    # O limite chega ao searcher...
    assert [call[1] for call in dense.calls] == [3]
    assert [call[1] for call in fts.calls] == [3]
    # ...e o truncamento defensivo usa o mesmo N, mesmo o searcher ignorando-o.
    por_fonte = coletor.por_fonte()
    assert por_fonte["dense"] == ("d0", "d1", "d2")
    assert por_fonte["fts"] == ("f0", "f1", "f2")
    assert [item.device_id for item in result] == ["d0", "d1", "d2", "f0", "f1", "f2"]


def test_hybrid_search_de_200_nao_e_silenciosamente_cortado_em_50() -> None:
    # O bug que E5.1 corrige: profundidade 200 sem o corte da constante 50.
    dense = FakeSearcher({MENSAGEM: [hit(f"d{index}") for index in range(60)]})
    fts = FakeSearcher({MENSAGEM: [hit(f"f{index}") for index in range(60)]})

    result = hybrid_search(make_plan(MENSAGEM), dense=dense, fts=fts, per_search_limit=200)

    assert [call[1] for call in dense.calls] == [200]
    assert [call[1] for call in fts.calls] == [200]
    assert len(result) == 120  # 60 + 60; com o corte de 50 seriam 100
    assert "d59" in {item.device_id for item in result}


def test_caminho_target_continua_com_top_100_mesmo_com_per_search_limit() -> None:
    qdrant = FakeSearcher({MENSAGEM: [hit(f"q{index}") for index in range(150)]})

    result = hybrid_search(
        make_plan(MENSAGEM),
        dense=FakeSearcher(),
        fts=FakeSearcher(),
        qdrant=qdrant,
        path="target",
        per_search_limit=7,
    )

    assert [call[1] for call in qdrant.calls] == [TARGET_BM25_LIMIT]
    assert len(result) == TARGET_BM25_LIMIT


@pytest.mark.parametrize("invalido", [0, -1])
def test_hybrid_search_rejeita_per_search_limit_nao_positivo(invalido: int) -> None:
    with pytest.raises(ValueError, match="per_search_limit must be positive"):
        hybrid_search(
            make_plan(MENSAGEM),
            dense=FakeSearcher(),
            fts=FakeSearcher(),
            per_search_limit=invalido,
        )


def test_per_search_limit_segue_exportado_como_default_historico() -> None:
    # Chamadas antigas e sweeps continuam válidos: nada muda para quem não passa o argumento.
    assert PER_SEARCH_LIMIT == 50
    default = inspect.signature(hybrid_search).parameters["per_search_limit"].default
    assert default == PER_SEARCH_LIMIT
