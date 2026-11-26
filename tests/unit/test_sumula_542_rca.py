"""RCA harness for stj-sum-542 (item 1.3).

The seven tests below characterize the behaviour in force.  Every number quoted
in docs/reviews/rca-stj-sum-542.md is recomputed here, offline: no Postgres, no
Qdrant, no network, no writes.  They pin the current behaviour so the diagnosis
stays auditable, and they break when it changes.  Test 4 is the case in point:
it was written to break when the expansion rule was fixed, and it did; since item
1.3b it records the fixed state -- the restricted triggers for representar,
queixa and autorizar, with 9 of the 11 questions expanding (the six denunci* ones
plus q032, q036 and q038) and q039/q040 staying out.  What the harness still
cannot reach is the warm index: no rank and no recall claim for the questions
that started expanding -- the report says so in §9 instead of estimating.

data/eval/_pools_150.json is a derived artifact and is NOT versioned
(.gitignore:47), so tests 2 and 7 skip -- with a nominal reason -- on a clean
clone (5 passed, 2 skipped) and pass where the artifact exists (7 passed).
Never xfail: a number that cannot be recomputed is "not measured", and the
report says so.
"""

from __future__ import annotations

import json
import statistics
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from src.eval.metrics import recall_at_k
from src.retrieve.query import expand_legal_query
from src.textnorm import build_fts_terms, normalize_search_text

ROOT = Path(__file__).resolve().parents[2]
POOLS = ROOT / "data" / "eval" / "_pools_150.json"
QUESTIONS = ROOT / "data" / "eval" / "questions_150.jsonl"
SEED = ROOT / "data" / "seed" / "stj-sumulas.jsonl"
ARMS = ROOT / "data" / "eval" / "arms_denso.json"
SWEEP = ROOT / "data" / "eval" / "sweep_retrieval.json"
PROCESSED = ROOT / "data" / "processed"

GOLD_REF = "stj-sum-542"
#: As 11 perguntas do dataset cujo unico dispositivo-ouro e a Sumula 542.
GOLD_QIDS = ("q002",) + tuple(f"q0{number}" for number in range(31, 41))
#: Sem denunci* na consulta, a regra 1 de src/retrieve/query.py nao dispara.
NAO_EXPANDEM = frozenset({"q032", "q036", "q038", "q039", "q040"})
#: Perguntas sem nenhum termo de conteudo em comum com o chunk da 542.
SEM_SOBREPOSICAO = frozenset(
    {"q002", "q031", "q032", "q033", "q035", "q036", "q037", "q038", "q039"}
)
VARIANTS = ("raw", "expanded")
LEGS = ("dense", "fts")
#: Fontes que scripts/load_parsed_corpus.py:14 carrega por padrao.
FONTES_PADRAO = ("lmp", "cp", "cpp", "cnj-rc-5-2020")
#: Mediana medida em 2026-11-25 sobre as fontes acima + seed (n=4.991).
MEDIANA_CORPUS = 0.3721

requer_pools = pytest.mark.skipif(
    not POOLS.is_file(),
    reason=(
        "data/eval/_pools_150.json e derivado e nao versionado (.gitignore:47); "
        "sem ele o rank nao pode ser recalculado"
    ),
)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def _perguntas() -> dict[str, dict[str, Any]]:
    return {str(row["id"]): row for row in _read_jsonl(QUESTIONS)}


def _seed() -> dict[str, dict[str, Any]]:
    return {str(row["device_id"]): row for row in _read_jsonl(SEED)}


def _pools() -> dict[str, dict[str, Any]]:
    return json.loads(POOLS.read_text(encoding="utf-8"))


def _rank(pool: dict[str, Any], variant: str, leg: str, device: str = GOLD_REF) -> int | None:
    """Posicao 1-based do dispositivo na lista; None quando ausente.

    O segundo campo de cada item do pool e norm_version_id
    (scripts/sweep_retrieval.py:45-46), nao o score: a ordem da lista e o rank.
    """

    for rank, (device_id, _version) in enumerate(pool[variant][leg], start=1):
        if device_id == device:
            return rank
    return None


def _texto_indexacao(row: dict[str, Any]) -> str:
    """Reproduz src/index/chunk.py:320: contexto, quebra de linha, literal.

    E o texto do DENSE (src/index/embed.py:457), nao o do search_vector; entra
    no teste 5 apenas para conferir que a intersecao e a mesma de search_text.
    """

    return f"{row['contexto']}\n{row['texto_literal']}"


def _answerable(row: dict[str, Any]) -> bool:
    """Predicado de _is_answerable (src/eval/run.py), replicado no harness para nao
    depender de src.eval.run, modulo de outro item em edicao concorrente.
    """

    return bool(row["device_ids"]) and row["categoria"] not in (
        "emergencia",
        "fora_do_corpus",
    )


def _corpus_shares() -> list[float] | None:
    """Fracao de contexto por linha do corpus indexavel; None se nao houver corpus."""

    paths = [PROCESSED / f"{name}.jsonl" for name in FONTES_PADRAO]
    if not all(path.is_file() for path in paths) or not SEED.is_file():
        return None
    rows = [row for path in paths for row in _read_jsonl(path)]
    rows.extend(_read_jsonl(SEED))
    shares: list[float] = []
    for row in rows:
        contexto = str(row["contexto"]).split()
        literal = str(row["texto_literal"]).split()
        if contexto or literal:
            shares.append(len(contexto) / (len(contexto) + len(literal)))
    return shares


def test_542_existe_na_semente_e_esta_vigente() -> None:
    """H1(a): o dispositivo existe, esta vigente e tem ponto no Qdrant.

    Sem isto, "nao esta indexado" seria uma hipotese viva.  Com isto, a
    ausencia nos pools so pode ser explicada pela consulta.
    """

    seed = _seed()
    assert GOLD_REF in seed
    row = seed[GOLD_REF]
    assert row["norm_id"] == "stj-sumulas"
    assert row["vigencia_status"] == "vigente"
    assert row["vigencia_inicio"] == "2015-08-31"
    assert row["qdrant_point_id"] == "f50bce10-9320-5aa3-8916-38bf78c0dea0"
    assert "lesao corporal" in normalize_search_text(str(row["texto_literal"]))


@requer_pools
def test_542_aparece_em_pool_e_no_rank_1() -> None:
    """H1(c) refutada: o ponto aparece nos pools e chega ao rank 1.

    Medido em data/eval/_pools_150.json (2026-11-25): 7 das 11 perguntas tem a
    542 em algum pool, todas com posto <= 6; so q032, q036, q038 e q039 nunca
    aparecem.  O rank 1 derruba a tese de "e indexacao": um ponto fora do
    indice nao poderia ser o primeiro resultado.
    """

    pools = _pools()
    assert len(pools) == 110
    for pool in pools.values():
        for variant in VARIANTS:
            for leg in LEGS:
                assert len(pool[variant][leg]) == 50

    ranks = {
        (qid, variant, leg): _rank(pools[qid], variant, leg)
        for qid in GOLD_QIDS
        for variant in VARIANTS
        for leg in LEGS
    }
    visiveis = {
        qid: [rank for (key, rank) in ranks.items() if key[0] == qid and rank is not None]
        for qid in GOLD_QIDS
    }
    aparecem = {qid for qid, found in visiveis.items() if found}
    assert len(aparecem) == 7
    assert set(GOLD_QIDS) - aparecem == {"q032", "q036", "q038", "q039"}
    assert max(min(found) for found in visiveis.values() if found) <= 6

    assert ranks[("q034", "raw", "dense")] == 4
    assert ranks[("q034", "expanded", "dense")] == 1
    assert ranks[("q035", "expanded", "dense")] == 1
    assert ranks[("q037", "expanded", "dense")] == 1
    assert ranks[("q002", "expanded", "fts")] == 1
    assert ranks[("q031", "expanded", "fts")] == 1
    assert ranks[("q040", "raw", "dense")] == 6
    assert ranks[("q040", "expanded", "dense")] == 6


def test_contexto_do_542_nao_domina() -> None:
    """H2 refutada: o contexto deterministico nao domina a representacao.

    texto_indexacao e contexto + quebra de linha + texto_literal
    (src/index/chunk.py:320).  Para a 542 sao 7 palavras de contexto contra 19
    de literal: 7/26 = 0,2692.  A mediana medida sobre as fontes que
    load_parsed_corpus.py carrega por padrao + o seed (n=4.991) e 0,3721, ou
    seja a 542 fica no percentil 22,4% -- MENOS dominada por contexto do que
    78% do corpus.

    A constante 0,3721 e a ancora medida NESTE host.  data/processed e
    gitignored (.gitignore:24), entao em clone limpo o teste nao recalcula a
    mediana: usa a ancora, e o doc §9 declara essa dependencia.  Quando
    data/processed existe, a mediana e recalculada e o invariante
    share < mediana e conferido.
    """

    row = _seed()[GOLD_REF]
    contexto = str(row["contexto"]).split()
    literal = str(row["texto_literal"]).split()
    share = len(contexto) / (len(contexto) + len(literal))

    assert (len(contexto), len(literal)) == (7, 19)
    assert share == pytest.approx(7 / 26)
    assert round(share, 4) == 0.2692
    assert share < MEDIANA_CORPUS

    shares = _corpus_shares()
    if shares is not None:
        assert share < statistics.median(shares)


def test_expansao_so_dispara_com_denuncia() -> None:
    """Registro do estado da expansao depois do item 1.3b.

    O nome e historico.  Na RCA (§6) este teste era a caracterizacao de que a
    expansao so disparava com denunci*: foi escrito para quebrar quando a
    correcao entrasse -- e quebrou.  Agora ele registra o novo estado, e quebra
    de novo se alguem mudar o alcance sem atualizar este teste.

    Antes (RCA §6): 6 das 11 perguntas expandiam, todas as que dizem denunciar
    ou denuncia; q032, q036, q038, q039 e q040 nao.  Depois dos gatilhos de
    representar, queixa e autorizar (src/retrieve/query.py, item 1.3b, texto da
    regra 1): 9 expandem -- as 6 de denunci* mais q032, q036 e q038 -- e 2
    seguem fora: q039 (boletim, RCA §8) e q040 ("a acao e publica", RCA §7).
    NAO_EXPANDEM continua sendo a baseline da regra 1: as 5 que ela nao alcanca.
    """

    perguntas = _perguntas()
    expandem = {
        qid
        for qid in GOLD_QIDS
        if expand_legal_query(str(perguntas[qid]["pergunta"]))
        != str(perguntas[qid]["pergunta"]).strip()
    }
    # As tres cobertas pelo item 1.3b, com o MESMO texto anexado pela regra 1.
    cobertas_pelo_item_1_3b = frozenset({"q032", "q036", "q038"})
    assert expandem == (set(GOLD_QIDS) - NAO_EXPANDEM) | cobertas_pelo_item_1_3b
    assert expandem == set(GOLD_QIDS) - {"q039", "q040"}
    assert len(expandem) == 9
    for qid in sorted(NAO_EXPANDEM - cobertas_pelo_item_1_3b):
        texto = str(perguntas[qid]["pergunta"])
        assert expand_legal_query(texto) == texto.strip()


def test_sobreposicao_lexical_do_542() -> None:
    """H3: sem expansao, o denso so acha a 542 por palavra literal em comum.

    A comparacao usa search_text, o campo de onde o Postgres gera o
    search_vector (migrations/001_init.sql:120-122) -- nao o texto do denso.
    O mesmo resultado sai com texto_indexacao (contexto + quebra de linha +
    literal, src/index/chunk.py:320), e o teste confere os DOIS campos para que
    o rotulo "termos do FTS" nao dependa da escolha: a interseccao e identica
    nas 11 perguntas porque os termos extras do texto do denso (superior,
    tribunal, justica, relativa) nao aparecem em pergunta nenhuma.

    Nove das 11 perguntas tem zero termo em comum; q034 compartilha
    lesao/corporal e q040 compartilha acao/publica.  O vocabulario que a
    expansao anexa (acao penal publica, lesao corporal, violencia domestica) e
    exatamente o que cria essa ponte para as 6 perguntas com denunci*.
    """

    seed = _seed()[GOLD_REF]
    campos = {
        "search_text": set(build_fts_terms(str(seed["search_text"]))),
        "texto_indexacao": set(build_fts_terms(_texto_indexacao(seed))),
    }
    perguntas = _perguntas()
    for campo, chunk in campos.items():
        overlaps = {
            qid: set(build_fts_terms(str(perguntas[qid]["pergunta"]))) & chunk for qid in GOLD_QIDS
        }
        for qid in sorted(SEM_SOBREPOSICAO):
            assert overlaps[qid] == set(), (campo, qid)
        assert {"lesao", "corporal"} <= overlaps["q034"], campo
        assert {"acao", "publica"} <= overlaps["q040"], campo


def test_recall_acao_penal_do_corte() -> None:
    """O 0,33 de acao_penal e as 4 falhas, reconferidos no artefato.

    O corte ponta a ponta e test[:40]: 35 respondiveis + 3 fora-do-corpus + 2 de
    emergencia (auditoria §0).  O histograma por categoria bate com o de
    arms_denso.json nas 6 categorias, e as 6 perguntas de acao_penal sao
    exatamente as 6 do split test cujo ouro e stj-sum-542 -- derivacao, nao
    suposicao.  Quatro delas falham, logo 2/6 = 0,3333.

    Qual dos tres criterios de _question_failed reprovou q040 nao esta
    registrado no artefato (nao ha registro por pergunta); ver §7 do doc.
    """

    arm = json.loads(ARMS.read_text(encoding="utf-8"))["arms"]["rag_denso"]
    corte = [row for row in _read_jsonl(QUESTIONS) if row["split"] == "test"][:40]

    assert arm["n_questions"] == 40
    assert len(corte) == 40
    assert sum(1 for row in corte if _answerable(row)) == 35

    histograma = Counter(str(row["categoria"]) for row in corte)
    for categoria, dados in arm["by_category"].items():
        assert histograma[categoria] == dados["count"], categoria

    acao = [row for row in corte if row["categoria"] == "acao_penal"]
    esperado = {"q002", "q032", "q034", "q036", "q038", "q040"}
    assert {str(row["id"]) for row in acao} == esperado
    for row in acao:
        assert list(row["device_ids"]) == [GOLD_REF]

    falhas = set(arm["failures"]) & {str(row["id"]) for row in acao}
    assert falhas == {"q032", "q036", "q038", "q040"}
    assert arm["by_category"]["acao_penal"]["recall_at_10"] == pytest.approx(2 / 6)


@requer_pools
def test_pools_batem_com_o_sweep() -> None:
    """A fonte dos ranks e testada, nao presumida.

    Recalcula R@10 e R@50 do braco denso (variante expanded) a partir de
    _pools_150.json e fecha com os dois numeros externos:

    - R@10 = 0,7758 == dense__no_cap.recall_at_10 em sweep_retrieval.json;
    - R@50 = 0,9045 == 0,905 da auditoria §2.2 ("denso, sem teto").

    Se o artefato nao fosse ordem de posto, ou se expanded nao fosse
    expand_legal_query, nenhum dos dois fecharia.  E o que autoriza o doc a
    citar ranks que vem de um arquivo nao versionado.
    """

    pools = _pools()
    perguntas = _perguntas()
    sweep = {row["name"]: row for row in json.loads(SWEEP.read_text(encoding="utf-8"))}

    def media_recall(k: int) -> float:
        valores = [
            recall_at_k(
                [device for device, _version in pools[qid]["expanded"]["dense"][:k]],
                perguntas[qid]["device_ids"],
                k,
            )
            for qid in pools
        ]
        return sum(valores) / len(valores)

    r10 = round(media_recall(10), 4)
    bruto50 = media_recall(50)  # 99,5 / 110 = 0,904545...
    r50 = round(bruto50, 4)

    assert len(pools) == 110
    assert r10 == 0.7758
    assert sweep["dense__no_cap"]["recall_at_10"] == 0.7758
    assert r50 == 0.9045
    # 0,904545... exibido com 4 casas (0,9045) e com 3 (0,905, o numero da
    # auditoria §2.2 "denso, sem teto").  Arredondar o valor ja arredondado
    # daria 0,904 (half-even), por isso a ancora de 3 casas usa o bruto.
    assert round(bruto50, 3) == 0.905
    # O sweep trunca a lista em max_devices=10 (scripts/sweep_retrieval.py:190),
    # entao o recall_at_50 dele e o proprio recall_at_10; o 0,905 acima vem de
    # recontar o pool ate 50.
    assert sweep["dense__no_cap"]["recall_at_50"] == sweep["dense__no_cap"]["recall_at_10"]
