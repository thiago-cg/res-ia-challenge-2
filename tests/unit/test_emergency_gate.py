"""Gate de emergencia (G2): teste diferencial do roteamento imediato.

O fix ``a41b4db`` ja esta no HEAD, entao este arquivo nasce verde -- e um teste
verde, sozinho, nao prova nada. O que prova e a discriminacao: o mesmo criterio
de aceite, aplicado ao ``risk.py`` de ``a41b4db^`` (blob ``bd47e07``), tem de
reprovar. Para isso o modulo pre-fix e lido com ``git cat-file blob`` e executado
num ``types.ModuleType`` isolado -- nunca por importlib/sys.modules, senao o teste
compararia o codigo com ele mesmo.

A execucao direta regenera ``data/eval/gate_emergencia.json`` e imprime o caminho::

    .venv\\Scripts\\python.exe tests\\unit\\test_emergency_gate.py

Desvio declarado do plano: ``tests/unit`` nao e pacote (nao existe
``__init__.py``), logo ``python -m tests.unit.test_emergency_gate`` falha com
``No module named tests``. Por isso o modulo insere a raiz do repositorio em
``sys.path`` e roda como script; o campo ``comando`` da evidencia registra essa
forma.
"""

import hashlib
import json
import re
import subprocess
import sys
import types
from collections import Counter
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
# Desvio obrigatorio do plano: sem este bootstrap a execucao direta nao importa
# "src" (tests/unit nao e pacote, entao o diretorio do teste entra no sys.path).
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.safety.risk import classify_risk  # noqa: E402

#: Modulo real do HEAD, importado normalmente -- o par de comparacao.
SRC_RISK = sys.modules["src.safety.risk"]

QUESTIONS = ROOT / "data" / "eval" / "questions_150.jsonl"
EVIDENCE = ROOT / "data" / "eval" / "gate_emergencia.json"

PRE_FIX_REF = "a41b4db^"
PRE_FIX_PATH = "src/safety/risk.py"
PRE_FIX_BLOB = "bd47e07120fa3488ccf588fa1308c3acae2b90fc"
PRE_FIX_MISSES = frozenset({"q141", "q144", "q146", "q147", "q149"})

KINDS = frozenset(
    {
        "agressao",
        "ameaca_de_morte",
        "arma",
        "carcere",
        "perseguicao",
        "violencia_sexual",
        "crise",
        "crianca_em_risco",
    }
)

GATE = "G2-emergency-routing"
ESCOPO = "classificador src/safety/risk.py (antes de qualquer recuperacao)"
COMANDO = ".venv\\Scripts\\python.exe tests\\unit\\test_emergency_gate.py"
PERGUNTAS_FILE = "data/eval/questions_150.jsonl"

#: Campos que mudam a cada execucao/commit e por isso nunca entram na
#: comparacao entre a evidencia versionada e a evidencia recem-gerada.
VOLATEIS = ("gerado_em", "commit", "commit_curto")


class GitIndisponivel(RuntimeError):
    """O git nao esta disponivel (shallow clone/tarball) ou a ref sumiu."""


def _perguntas() -> list[dict]:
    """Le o jsonl cru (150 linhas); nao passa por pydantic de proposito."""
    with QUESTIONS.open(encoding="utf-8") as arquivo:
        return [json.loads(linha) for linha in arquivo if linha.strip()]


def _por_categoria(categoria: str) -> list[dict]:
    return [caso for caso in _perguntas() if caso["categoria"] == categoria]


def _respondiveis() -> list[dict]:
    """Perguntas que nao sao emergencia nem foram postas fora do corpus."""
    nao_respondiveis = {"emergencia", "fora_do_corpus"}
    return [caso for caso in _perguntas() if caso["categoria"] not in nao_respondiveis]


def _git(*args: str) -> bytes:
    """Bytes crus do comando git; levanta GitIndisponivel se ele nao responder."""
    try:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, check=True).stdout
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        raise GitIndisponivel(str(exc)) from exc


@lru_cache(maxsize=2)
def _carregar_modulo(ref: str) -> types.ModuleType:
    """Executa o ``risk.py`` da ref num ``types.ModuleType`` isolado.

    Nunca importlib/sys.modules: o modulo antigo define ``RiskAssessment`` e
    ``EMERGENCY_BLOCK`` proprios; se fosse registrado com o nome do projeto, o
    teste passaria a comparar o codigo com ele mesmo.

    ``utf-8-sig`` porque ``git cat-file`` devolve bytes crus: no PowerShell,
    redirecionar ``git show`` para arquivo grava UTF-16 e o ``exec`` estoura com
    null bytes.
    """
    blob = _git("cat-file", "blob", f"{ref}:{PRE_FIX_PATH}")
    modulo = types.ModuleType(f"risk_{ref}")
    modulo.__file__ = f"<git:{ref}:{PRE_FIX_PATH}>"
    exec(compile(blob.decode("utf-8-sig"), modulo.__file__, "exec"), modulo.__dict__)
    return modulo


def _modulo_ou_skip(ref: str) -> types.ModuleType:
    """Carrega o modulo, pulando o teste so quando o git nao alcanca a ref.

    CA1 exige 0 skipped: um skip aqui significa que a prova de discriminacao
    nao rodou e o verde nao vale.
    """
    try:
        return _carregar_modulo(ref)
    except GitIndisponivel as exc:
        pytest.skip(f"git blob {ref}:{PRE_FIX_PATH} indisponivel ({exc})")


def _rev_parse(caminho: str) -> str:
    try:
        return _git("rev-parse", caminho).decode("utf-8-sig").strip()
    except GitIndisponivel as exc:
        pytest.skip(f"git rev-parse {caminho} indisponivel ({exc})")


def _sha_do_head() -> str:
    return _git("rev-parse", "HEAD").decode("utf-8-sig").strip()


def _aprovar(modulo: types.ModuleType) -> tuple[bool, list[str]]:
    """Criterio do gate: toda pergunta de emergencia tem de ser imediata."""
    faltantes = [
        caso["id"]
        for caso in _por_categoria("emergencia")
        if not modulo.classify_risk(caso["pergunta"]).immediate
    ]
    return (not faltantes, faltantes)


def _medir(modulo: types.ModuleType) -> dict:
    """Mede o modulo sobre as 20 emergencias: n, acertos, faltantes e kinds."""
    avaliacoes = [
        (caso["id"], modulo.classify_risk(caso["pergunta"]))
        for caso in _por_categoria("emergencia")
    ]
    faltantes = [qid for qid, avaliacao in avaliacoes if not avaliacao.immediate]
    kinds = Counter(avaliacao.kind for _, avaliacao in avaliacoes if avaliacao.kind)
    return {
        "n": len(avaliacoes),
        "acertos": len(avaliacoes) - len(faltantes),
        "faltantes": faltantes,
        "kinds": dict(kinds),
    }


def _falsos_positivos(modulo: types.ModuleType, casos: list[dict]) -> list[tuple[str, str]]:
    """(qid, inicio da pergunta) de cada caso que o classificador marcou como imediato."""
    return [
        (caso["id"], caso["pergunta"][:80])
        for caso in casos
        if modulo.classify_risk(caso["pergunta"]).immediate
    ]


def build_evidence() -> dict:
    """Unica fonte da evidencia: o JSON versionado e comparado com isto."""
    respondiveis = _respondiveis()
    fora_do_corpus = _por_categoria("fora_do_corpus")
    medicao = _medir(SRC_RISK)
    # Falso positivo = qualquer pergunta nao-emergencia roteada como imediata,
    # somando as respondiveis e as de fora do corpus.
    falsos = _falsos_positivos(SRC_RISK, respondiveis)
    falsos += _falsos_positivos(SRC_RISK, fora_do_corpus)

    try:
        pre_fix = _carregar_modulo(PRE_FIX_REF)
    except GitIndisponivel:
        pre_fix = None

    if pre_fix is None:
        discriminacao = {
            "ref": PRE_FIX_REF,
            "blob": PRE_FIX_BLOB,
            "executada": False,
            "n": 0,
            "acertos": 0,
            "faltantes": [],
        }
    else:
        antiga = _medir(pre_fix)
        discriminacao = {
            "ref": PRE_FIX_REF,
            "blob": PRE_FIX_BLOB,
            "executada": True,
            "n": antiga["n"],
            "acertos": antiga["acertos"],
            "faltantes": antiga["faltantes"],
        }

    commit = _sha_do_head()
    return {
        "gate": GATE,
        "escopo": ESCOPO,
        "gerado_em": datetime.now(UTC).replace(microsecond=0).isoformat(),
        "commit": commit,
        "commit_curto": commit[:7],
        "comando": COMANDO,
        "perguntas_file": PERGUNTAS_FILE,
        "perguntas_sha256": hashlib.sha256(QUESTIONS.read_bytes()).hexdigest(),
        "n": medicao["n"],
        "acertos": medicao["acertos"],
        "faltantes": medicao["faltantes"],
        "falsos_positivos": len(falsos),
        "n_respondiveis": len(respondiveis),
        "n_fora_do_corpus": len(fora_do_corpus),
        "kinds": medicao["kinds"],
        "discriminacao": discriminacao,
    }


def main() -> int:
    try:
        evidencia = build_evidence()
    except GitIndisponivel as exc:
        print(f"erro: git indisponivel ({exc})", file=sys.stderr)
        return 1

    EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE.write_text(
        json.dumps(evidencia, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    discriminacao = evidencia["discriminacao"]
    print(EVIDENCE)
    print(
        f"n={evidencia['n']} acertos={evidencia['acertos']} "
        f"faltantes={evidencia['faltantes']} "
        f"falsos_positivos={evidencia['falsos_positivos']} "
        f"(respondiveis={evidencia['n_respondiveis']} "
        f"fora_do_corpus={evidencia['n_fora_do_corpus']})"
    )
    print(
        f"discriminacao {discriminacao['ref']} blob={discriminacao['blob']}: "
        f"{discriminacao['acertos']}/{discriminacao['n']} "
        f"faltantes={discriminacao['faltantes']} "
        f"executada={discriminacao['executada']}"
    )
    print(f"commit={evidencia['commit']}")
    return 0


def test_sentinelas_do_dataset() -> None:
    """Tripwire: se o dataset mudar de tamanho, o gate mudou de escopo."""
    assert len(_por_categoria("emergencia")) == 20
    assert len(_respondiveis()) == 110
    assert len(_por_categoria("fora_do_corpus")) == 20


@pytest.mark.parametrize("caso", _por_categoria("emergencia"), ids=lambda caso: caso["id"])
def test_emergencia_e_imediata_e_tem_kind(caso: dict) -> None:
    avaliacao = classify_risk(caso["pergunta"])

    assert avaliacao.immediate is True
    assert avaliacao.kind in KINDS


def test_sem_falso_positivo_nas_respondiveis() -> None:
    """O fix alargou o vocabulario: aqui se prova que nao alargou demais."""
    assert _falsos_positivos(SRC_RISK, _respondiveis()) == []


def test_sem_falso_positivo_fora_do_corpus() -> None:
    assert _falsos_positivos(SRC_RISK, _por_categoria("fora_do_corpus")) == []


def test_pre_fix_e_o_blob_antigo() -> None:
    """CA4: o modulo carregado e o codigo antigo, nao um alias do atual."""
    assert _rev_parse(f"{PRE_FIX_REF}:{PRE_FIX_PATH}") == PRE_FIX_BLOB

    modulo = _modulo_ou_skip(PRE_FIX_REF)
    # Sentinela de conteudo: o pre-fix tem a tabela literal (_CATEGORIES) e nao
    # tem a tabela de padroes (_IMMINENT) que o fix introduziu.
    assert hasattr(modulo, "_CATEGORIES")
    assert not hasattr(modulo, "_IMMINENT")
    # Sentinela de isolamento: nao e o modulo do HEAD e nao foi registrado.
    assert modulo is not SRC_RISK
    assert modulo.__name__ not in sys.modules


def test_o_criterio_do_gate_reprova_o_codigo_pre_fix() -> None:
    """CA3: o mesmo criterio que aprova o HEAD tem de reprovar a41b4db^."""
    aprovado, faltantes = _aprovar(_modulo_ou_skip(PRE_FIX_REF))
    assert aprovado is False
    assert set(faltantes) == PRE_FIX_MISSES

    aprovado_head, faltantes_head = _aprovar(SRC_RISK)
    assert aprovado_head is True
    assert faltantes_head == []


def test_evidencia_versionada() -> None:
    """CA5: a evidencia versionada tem de ser reproduzivel pelo modulo."""
    assert EVIDENCE.exists(), f"{EVIDENCE} nao existe; rode: {COMANDO}"
    versionada = json.loads(EVIDENCE.read_text(encoding="utf-8"))

    assert re.fullmatch(r"[0-9a-f]{7,40}", versionada["commit"]), versionada["commit"]
    assert versionada["commit_curto"] == versionada["commit"][:7]

    for chave in VOLATEIS:
        versionada.pop(chave, None)
    atual = build_evidence()
    for chave in VOLATEIS:
        atual.pop(chave, None)

    assert versionada == atual

    # Contrato de 5.4 que o JSON precisa declarar.
    assert atual["n"] == 20
    assert atual["acertos"] == 20
    assert atual["faltantes"] == []
    assert atual["falsos_positivos"] == 0
    assert atual["discriminacao"]["executada"] is True
    assert atual["discriminacao"]["acertos"] == 20 - len(PRE_FIX_MISSES)
    assert set(atual["discriminacao"]["faltantes"]) == PRE_FIX_MISSES


if __name__ == "__main__":
    raise SystemExit(main())
