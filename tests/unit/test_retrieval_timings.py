"""E4.3: latencia por etapa medida no servico de recuperacao.

O relogio e falso e injetado por `monkeypatch` em `time.perf_counter` (o mesmo
objeto stdlib que o servico chama como `time.perf_counter()`): a lista dada ao
`RelogioFalso` e a duracao (em segundos) de cada trecho medido, na ordem em que o
codigo le o relogio.  Um valor no lugar errado -- uma etapa que troque de ordem -- falha o
teste, e uma etapa medida duas vezes aparece na contagem de chamadas.

``embed`` e ``fuse`` nao existem no contrato desta etapa: o embed acontece dentro
do searcher e o RRF dentro de ``hybrid_search``, que e medido inteiro como
``search``.  Inventar os dois nomes seria medir a mesma busca duas vezes.

Protocolo do host: nada de ``tmp_path`` (a ACL do diretorio temporario nega
listdir nesta maquina); estes testes nao tocam disco nem rede.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any

import pytest

from src.config import Settings
from src.retrieve.query import default_facts
from src.services.retrieval import DepsRecuperacao, Recuperacao, recuperar
from tests.unit.relogio_falso import RelogioFalso
from tests.unit.test_api import FakeRepo as ApiFakeRepo
from tests.unit.test_api import make_row

MENSAGEM = "qual o prazo da medida protetiva de urgencia?"
DEVICE = "lmp/art22"


# ---------------------------------------------------------------------------
# Fakes do caminho de producao (mesmo desenho de test_retrieval_pool).
# ---------------------------------------------------------------------------


def hit(device_id: str, version: int = 1, score: float = 1.0) -> dict[str, Any]:
    return {"device_id": device_id, "norm_version_id": version, "score": score}


class SearcherFixo:
    def __init__(self, hits: Sequence[Mapping[str, Any]] = ()) -> None:
        self.hits = [dict(item) for item in hits]
        self.calls: list[tuple[str, int]] = []

    def search(self, query: str, limit: int, data_fato: Any = None) -> list[dict[str, Any]]:
        self.calls.append((query, limit))
        return [dict(item) for item in self.hits]


class DenseQueFalha:
    def search(self, query: str, limit: int, data_fato: Any = None) -> list[Any]:
        raise RuntimeError("banco fora do ar")


SETTINGS = Settings(_env_file=None, query_expansion=False)


def repo(*device_ids: str, version: int = 1) -> Any:
    return ApiFakeRepo([make_row(device_id=item, version=version) for item in device_ids])


def deps(
    dense: Any = None,
    fts: Any = None,
    *,
    repo_fake: Any = None,
    rescore: Any = None,
    coletar_pools: bool = False,
) -> DepsRecuperacao:
    return DepsRecuperacao(
        repo=repo_fake if repo_fake is not None else repo(DEVICE),
        settings=SETTINGS,
        dense=dense if dense is not None else SearcherFixo([hit(DEVICE)]),
        fts=fts if fts is not None else SearcherFixo([hit(DEVICE)]),
        rescore=rescore,
        coletar_pools=coletar_pools,
    )


# ---------------------------------------------------------------------------
# As cinco etapas, na ordem em que rodam, com o valor que o relogio deu.
# ---------------------------------------------------------------------------


def test_recuperar_mede_as_cinco_etapas_na_ordem_do_caminho_real(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    relogio = RelogioFalso([0.125, 0.5, 2.0, 0.25, 0.0625])
    monkeypatch.setattr(time, "perf_counter", relogio)
    dense = SearcherFixo([hit(DEVICE)])

    rec = recuperar(MENSAGEM, None, deps(dense=dense))

    assert rec.abstencao is None
    assert rec.timings == {
        "expand": 125.0,
        "search": 500.0,
        "rerank": 2000.0,
        "hydrate": 250.0,
        "expand_context": 62.5,
    }
    assert list(rec.timings) == ["expand", "search", "rerank", "hydrate", "expand_context"]
    assert all(isinstance(valor, float) for valor in rec.timings.values())
    # Duas chamadas por etapa e uma unica busca: nada foi medido nem rodado duas vezes.
    assert relogio.chamadas == 10
    assert len(dense.calls) == 1


def test_recuperar_com_rescore_hidrata_o_pool_antes_do_rerank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    relogio = RelogioFalso([0.125, 0.5, 0.25, 2.0, 0.0625])
    monkeypatch.setattr(time, "perf_counter", relogio)
    vistos: list[int] = []

    def rescore(pergunta: str, candidates: Sequence[Any]) -> list[Any]:
        vistos.append(len(candidates))
        return list(candidates)

    rec = recuperar(MENSAGEM, None, deps(rescore=rescore))

    assert rec.abstencao is None
    assert list(rec.timings) == ["expand", "search", "hydrate", "rerank", "expand_context"]
    assert rec.timings == {
        "expand": 125.0,
        "search": 500.0,
        "hydrate": 250.0,
        "rerank": 2000.0,
        "expand_context": 62.5,
    }
    # O pool foi hidratado uma vez so: medir nao duplicou o trabalho.
    assert vistos == [1]
    assert relogio.chamadas == 10


def test_timings_nao_inventam_embed_nem_fuse(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "perf_counter", RelogioFalso([0.125, 0.5, 2.0, 0.25, 0.0625]))

    rec = recuperar(MENSAGEM, None, deps())

    assert "embed" not in rec.timings
    assert "fuse" not in rec.timings
    assert set(rec.timings) == {"expand", "search", "rerank", "hydrate", "expand_context"}


# ---------------------------------------------------------------------------
# Abstencao: registra o que rodou ate ali, nunca um zero no lugar do nao medido.
# ---------------------------------------------------------------------------


def test_abstencao_sem_candidatos_registra_so_o_que_rodou(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    relogio = RelogioFalso([0.125, 0.5])
    monkeypatch.setattr(time, "perf_counter", relogio)

    rec = recuperar(MENSAGEM, None, deps(dense=SearcherFixo(), fts=SearcherFixo()))

    assert rec.abstencao == "nenhum_dispositivo_recuperado"
    assert rec.timings == {"expand": 125.0, "search": 500.0}
    assert relogio.chamadas == 4


def test_falha_na_busca_registra_o_tempo_das_etapas_que_rodaram(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "perf_counter", RelogioFalso([0.125, 0.5]))

    rec = recuperar(MENSAGEM, None, deps(dense=DenseQueFalha()))

    assert rec.abstencao == "falha_na_recuperacao"
    # A busca falhou depois de gastar tempo de parede: o numero e real, nao zero.
    assert rec.timings == {"expand": 125.0, "search": 500.0}


def test_recuperacao_que_nao_rodou_etapa_nenhuma_tem_timings_vazio() -> None:
    rec = Recuperacao(default_facts(), (MENSAGEM,))

    assert rec.timings == {}
    assert rec.pools is None


def test_recuperacao_posicional_antiga_continua_valida() -> None:
    # Campo novo e o ULTIMO: a construcao posicional de antes nao desloca.
    completo = Recuperacao(
        default_facts(), (MENSAGEM,), (), (), "nenhum_dispositivo_recuperado", True, None
    )

    assert completo.abstencao == "nenhum_dispositivo_recuperado"
    assert completo.explicita is True
    assert completo.pools is None
    assert completo.timings == {}


# ---------------------------------------------------------------------------
# O relogio e evidencia: nenhuma decisao depende dele.
# ---------------------------------------------------------------------------


def test_medicao_nao_muda_a_selecao_nem_a_ordem(monkeypatch: pytest.MonkeyPatch) -> None:
    dense = [hit("lmp/art22"), hit("lmp/art5")]
    fts = [hit("lmp/art5"), hit("lmp/art9")]
    repo_fake = repo("lmp/art22", "lmp/art5", "lmp/art9")

    monkeypatch.setattr(time, "perf_counter", RelogioFalso([0.125, 0.5, 2.0, 0.25, 0.0625]))
    com_relogio = recuperar(
        MENSAGEM, None, deps(SearcherFixo(dense), SearcherFixo(fts), repo_fake=repo_fake)
    )
    monkeypatch.undo()
    sem_relogio = recuperar(
        MENSAGEM, None, deps(SearcherFixo(dense), SearcherFixo(fts), repo_fake=repo_fake)
    )

    assert com_relogio.retrieved_ids == sem_relogio.retrieved_ids
    assert [item.model_dump() for item in com_relogio.devices] == [
        item.model_dump() for item in sem_relogio.devices
    ]
    assert com_relogio.abstencao is None
    # O tempo medido e evidencia: nao entra em nenhum campo de decisao.  Com o
    # relogio real as chaves sao as mesmas; so os valores deixam de ser fixos.
    assert set(sem_relogio.timings) == set(com_relogio.timings)
    assert all(valor > 0.0 for valor in sem_relogio.timings.values())
