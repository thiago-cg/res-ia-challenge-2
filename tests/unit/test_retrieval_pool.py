"""E3.3 (DEP-2b): pool por fonte no caminho de producao.

O pool e evidencia, nao insumo: nenhum teste daqui pode mudar ordem, pontuacao,
pesos, RRF, teto por artigo, rerank ou retrieved_ids.  O que se prova e que as
listas que a fusao ja usa (dense, fts, fused) sao reportadas na ordem em que a
fusao as usa, que ids nao sao inventados e que a abstencao continua igual.

Protocolo do host: nada de tmp_path (a ACL do diretorio temporario nega
listdir nesta maquina); estes testes nao tocam disco.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Any

from src.config import Settings
from src.contracts import QueryFacts, QueryPlan
from src.retrieve.hybrid import hybrid_search
from src.services.retrieval import DepsRecuperacao, Recuperacao, recuperar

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
    """Hit cru como os searchers devolvem; _as_retrieved aceita dict."""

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
    def __init__(self, results: dict[str, list[Any]] | None = None) -> None:
        self.results = results or {}
        self.calls: list[tuple[str, int, date | None]] = []

    def search(self, query: str, limit: int, data_fato: date | None = None) -> list[Any]:
        self.calls.append((query, limit, data_fato))
        return list(self.results.get(query, []))


class FakeRepo:
    """So get_device_version: sem lookup, a expansao degrada para a lista original."""

    def __init__(self, rows: Sequence[dict[str, Any]] = ()) -> None:
        self.rows = {(item["device_id"], item["norm_version_id"]): item for item in rows}

    def get_device_version(self, device_id: str, norm_version_id: int) -> Any | None:
        return self.rows.get((device_id, norm_version_id))


class Coletor:
    """Coletor de teste: guarda cada chamada exatamente como chegou."""

    def __init__(self) -> None:
        self.chamadas: list[tuple[str, tuple[str, ...]]] = []

    def __call__(self, fonte: str, ids: Sequence[str]) -> None:
        self.chamadas.append((fonte, tuple(ids)))

    def por_fonte(self) -> dict[str, tuple[str, ...]]:
        """Concatena por fonte, como o coletor do servico faz por subpergunta."""

        acumulado: dict[str, list[str]] = {}
        for fonte, ids in self.chamadas:
            acumulado.setdefault(fonte, []).extend(ids)
        return {fonte: tuple(ids) for fonte, ids in acumulado.items()}


SETTINGS = Settings(_env_file=None, query_expansion=False)


def deps(dense: Any, fts: Any, repo: Any = None, *, coletar_pools: bool = False) -> DepsRecuperacao:
    return DepsRecuperacao(
        repo=repo if repo is not None else FakeRepo(),
        settings=SETTINGS,
        dense=dense,
        fts=fts,
        coletar_pools=coletar_pools,
    )


# ---------------------------------------------------------------------------
# hybrid_search: coleta(fonte, ids) para dense, fts e fused, na ordem da fusao.
# ---------------------------------------------------------------------------


def test_hybrid_search_reporta_dense_fts_e_fused_na_ordem_da_fusao() -> None:
    # Ordem NAO alfabetica de proposito: um pool ordenado por id (mutacao
    # plausivel) tem de falhar aqui.
    dense = FakeSearcher({"p": [hit("d2"), hit("d1")]})
    fts = FakeSearcher({"p": [hit("f1"), hit("d2")]})
    coletor = Coletor()

    result = hybrid_search(make_plan("p"), dense=dense, fts=fts, coleta=coletor)

    # RRF com peso lexical 0.2: d2 soma as duas listas e sobe; d1 (rank 2 denso)
    # vem antes de f1 (rank 1 lexical).
    assert coletor.chamadas == [
        ("dense", ("d2", "d1")),
        ("fts", ("f1", "d2")),
        ("fused", ("d2", "d1", "f1")),
    ]
    assert [item.device_id for item in result] == ["d2", "d1", "f1"]


def test_coleta_nula_nao_muda_retorno_nem_ordem() -> None:
    dense = FakeSearcher({"p": [hit("d2"), hit("d1")]})
    fts = FakeSearcher({"p": [hit("f1"), hit("d2")]})

    sem_coleta = hybrid_search(make_plan("p"), dense=dense, fts=fts)
    com_none = hybrid_search(make_plan("p"), dense=dense, fts=fts, coleta=None)

    assert [item.model_dump() for item in sem_coleta] == [item.model_dump() for item in com_none]


def test_coleta_preserva_ids_por_fonte_sem_inventar() -> None:
    # "y" antes de "x": o pool preserva a ordem do searcher, nao a alfabetica.
    dense = FakeSearcher({"p": [hit("y"), hit("x", 1), hit("x", 2)]})
    fts = FakeSearcher({"p": [hit("z")]})
    coletor = Coletor()

    result = hybrid_search(make_plan("p"), dense=dense, fts=fts, coleta=coletor)

    por_fonte = coletor.por_fonte()
    assert por_fonte["dense"] == ("y", "x", "x")
    assert por_fonte["fts"] == ("z",)
    assert por_fonte["fused"] == ("y", "x", "x", "z")
    # Nenhum id fora do que os searchers devolveram.
    assert set(por_fonte["fused"]) <= {"x", "y", "z"}
    # Sem teto por artigo e max_candidates folgado, fused e exatamente o retorno.
    assert [item.device_id for item in result] == ["y", "x", "x", "z"]


def test_coleta_e_chamada_por_subpergunta_na_ordem_do_plano() -> None:
    dense = FakeSearcher({"p1": [hit("d1")], "p2": [hit("d2")]})
    fts = FakeSearcher({"p1": [hit("f1")], "p2": [hit("f2")]})
    coletor = Coletor()

    hybrid_search(make_plan("p1", "p2"), dense=dense, fts=fts, coleta=coletor)

    assert [fonte for fonte, _ in coletor.chamadas] == [
        "dense",
        "fts",
        "fused",
        "dense",
        "fts",
        "fused",
    ]
    assert [ids for fonte, ids in coletor.chamadas if fonte == "dense"] == [
        ("d1",),
        ("d2",),
    ]


# ---------------------------------------------------------------------------
# recuperar: Recuperacao.pools na forma exata, so quando o coletor esta ligado.
# ---------------------------------------------------------------------------


def test_recuperar_expoe_pools_na_forma_exata_e_na_ordem_da_fusao() -> None:
    dense = FakeSearcher({MENSAGEM: [hit("d2"), hit("d1")]})
    fts = FakeSearcher({MENSAGEM: [hit("f1"), hit("d2")]})
    repo = FakeRepo([row("d1"), row("d2"), row("f1")])

    com_pools = recuperar(MENSAGEM, None, deps(dense, fts, repo, coletar_pools=True))
    sem_pools = recuperar(MENSAGEM, None, deps(dense, fts, repo))

    assert com_pools.abstencao is None
    assert set(com_pools.pools or {}) == {"dense", "fts", "fused"}
    assert com_pools.pools is not None
    assert com_pools.pools["dense"] == ("d2", "d1")
    assert com_pools.pools["fts"] == ("f1", "d2")
    assert com_pools.pools["fused"] == ("d2", "d1", "f1")
    assert all(isinstance(ids, tuple) for ids in com_pools.pools.values())
    assert all(
        isinstance(device_id, str)
        for ids in com_pools.pools.values()
        for device_id in ids
    )
    # O pool e evidencia: nao desloca a selecao nem o retrieved_ids.
    assert com_pools.retrieved_ids == ("d2", "d1", "f1")
    assert com_pools.retrieved_ids == sem_pools.retrieved_ids
    assert sem_pools.pools is None


def test_recuperar_sem_coletor_nao_paga_nem_expoe_pool() -> None:
    dense = FakeSearcher({MENSAGEM: [hit("d1")]})
    fts = FakeSearcher({MENSAGEM: [hit("f1")]})
    repo = FakeRepo([row("d1"), row("f1")])

    rec = recuperar(MENSAGEM, None, deps(dense, fts, repo))

    assert rec.abstencao is None
    assert rec.pools is None
    assert rec.retrieved_ids == ("d1", "f1")


def test_recuperacao_continua_construivel_sem_pools_e_posicional() -> None:
    from src.retrieve.query import default_facts

    facts = default_facts()
    minimo = Recuperacao(facts, (MENSAGEM,))
    assert minimo.pools is None
    assert minimo.retrieved_ids == ()
    assert minimo.abstencao is None

    completo = Recuperacao(facts, (MENSAGEM,), (), (), "nenhum_dispositivo_recuperado", True)
    assert completo.pools is None
    assert completo.abstencao == "nenhum_dispositivo_recuperado"
    assert completo.explicita is True


def test_abstencao_por_pool_vazio_continua_igual_com_coleta_ligada() -> None:
    dense = FakeSearcher({MENSAGEM: []})
    fts = FakeSearcher({MENSAGEM: []})

    for coletar in (False, True):
        rec = recuperar(MENSAGEM, None, deps(dense, fts, coletar_pools=coletar))
        assert rec.abstencao == "nenhum_dispositivo_recuperado"
        assert rec.devices == ()
        assert rec.retrieved_ids == ()

    com_coleta = recuperar(MENSAGEM, None, deps(dense, fts, coletar_pools=True))
    # Medido e vazio, nao "nao medido": as tres fontes foram consultadas.
    assert com_coleta.pools == {"dense": (), "fts": (), "fused": ()}


def test_falha_na_recuperacao_nao_vaza_pool_parcial() -> None:
    rec = recuperar(MENSAGEM, None, deps(None, None, coletar_pools=True))

    assert rec.abstencao == "falha_na_recuperacao"
    assert rec.pools is None
    assert rec.retrieved_ids == ()


def test_pool_e_evidencia_antes_do_teto_por_artigo() -> None:
    # Dois device_ids do mesmo artigo: o teto por artigo deixa so um no
    # contexto, mas as listas da fusao continuam com os dois.
    dense = FakeSearcher({MENSAGEM: [hit("lmp/art22"), hit("lmp/art22/par1")]})
    fts = FakeSearcher({MENSAGEM: []})
    repo = FakeRepo([row("lmp/art22"), row("lmp/art22/par1")])
    settings = Settings(
        _env_file=None,
        query_expansion=False,
        max_devices_per_article=1,
    )

    rec = recuperar(
        MENSAGEM,
        None,
        DepsRecuperacao(
            repo=repo,
            settings=settings,
            dense=dense,
            fts=fts,
            coletar_pools=True,
        ),
    )

    assert rec.abstencao is None
    # O teto por artigo fica com o device mais especifico do artigo...
    assert rec.retrieved_ids == ("lmp/art22/par1",)
    # ...e o pool, medido antes dele, preserva os dois na ordem da fusao.
    assert rec.pools is not None
    assert rec.pools["dense"] == ("lmp/art22", "lmp/art22/par1")
    assert rec.pools["fused"] == ("lmp/art22", "lmp/art22/par1")


def test_coleta_nao_e_truncada_pelo_max_candidates() -> None:
    # 2 subperguntas x (50 densos + 50 fts) = 200 ids fundidos; o retorno
    # respeita max_candidates, mas o pool registra a fusao inteira.
    dense = FakeSearcher(
        {
            "p1": [hit(f"d1-{index}") for index in range(50)],
            "p2": [hit(f"d2-{index}") for index in range(50)],
        }
    )
    fts = FakeSearcher(
        {
            "p1": [hit(f"f1-{index}") for index in range(50)],
            "p2": [hit(f"f2-{index}") for index in range(50)],
        }
    )
    coletor = Coletor()

    result = hybrid_search(
        make_plan("p1", "p2"),
        dense=dense,
        fts=fts,
        coleta=coletor,
        max_candidates=150,
    )

    assert len(result) == 150
    assert len(coletor.por_fonte()["dense"]) == 100
    assert len(coletor.por_fonte()["fused"]) == 200


def test_caminho_target_nao_reporta_pool() -> None:
    # Qdrant BM25 nao funde dense+fts: nao ha lista por fonte para reportar, e
    # inventar uma seria pior que declarar o pool como nao medido.
    qdrant = FakeSearcher({"p": [hit("q1"), hit("q2")]})
    coletor = Coletor()

    result = hybrid_search(
        make_plan("p"),
        dense=FakeSearcher(),
        fts=FakeSearcher(),
        qdrant=qdrant,
        path="target",
        coleta=coletor,
    )

    assert coletor.chamadas == []
    assert [item.device_id for item in result] == ["q1", "q2"]



