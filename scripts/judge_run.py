"""Juiz de correção, relevância, lastro e similaridade (item G6, fase F2).

Um LLM julga cada resposta do sidecar contra a `resposta_esperada` com DUAS rubricas isoladas:

- rubrica A (correção, relevância, similaridade) vê a resposta esperada e **não** vê o contexto;
- rubrica B (lastro no contexto entregue) vê o contexto e **não** vê a resposta esperada.

O arquivo julgado é **novo** (`<run>.judged.jsonl`): o sidecar original nunca é aberto para
escrita, e cada linha julgada é uma mutação cirúrgica do JSON original (só `judge` e
`trace.judge` mudam).  A evidência por chamada (`<run>.judge-calls.jsonl`) é append-only e é o
checkpoint do `--resume`.

Nada aqui mede NLI real nem cosseno: `faithfulness_nli` e `semantic_similarity` são opinião do
juiz LLM.  Nota fora da grade {0; 0,25; 0,5; 0,75; 1} é rejeitada, justificativa é obrigatória,
e um item que não afirma nada recebe `faithfulness_nli = null` (nunca 0).

Exit codes: 0 medido (mesmo com falhas parciais), 2 erro de setup, 3 calibração reprovada com
`--require-calibration`, 4 o artefato original mudou durante a rodada.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal, cast

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config import Settings  # noqa: E402
from src.eval.records import QuestionRecord, parse_record, read_records  # noqa: E402
from src.eval.run import EvalQuestion, load_questions  # noqa: E402
from src.generate.llm import LLMClient, LLMUnavailable, OpenRouterLLM  # noqa: E402
from src.generate.prompt import estimate_tokens  # noqa: E402

DEFAULT_QUESTIONS = ROOT / "data" / "eval" / "questions_150.jsonl"
DEFAULT_CALIBRATION = ROOT / "data" / "eval" / "judge_calibration.jsonl"
DEFAULT_RUNS_DIR = ROOT / "data" / "eval" / "runs"
DEFAULT_CORPUS = ROOT / "data" / "processed"
DEFAULT_SEED = ROOT / "data" / "seed" / "stj-sumulas.jsonl"
DEFAULT_MODEL = "openrouter/free"
FREE_MIN_INTERVAL = 10.0
RUBRIC_ID = "g6/judge/v1"
MIN_N = 10
MAX_ITEM_CALLS = 2
SAMPLE_SEED = 20261126
MAX_RAW_EVIDENCE = 4000
MAX_JUSTIFICATIVA = 400

GRADE: tuple[float, ...] = (0.0, 0.25, 0.5, 0.75, 1.0)
CAMPOS_CONTRATO = frozenset(
    {"answer_correctness", "answer_relevance", "faithfulness_nli", "semantic_similarity"}
)
CAMPOS_CORRECAO: tuple[str, ...] = (
    "answer_correctness",
    "answer_relevance",
    "semantic_similarity",
)
CAMPOS_LASTRO: tuple[str, ...] = ("faithfulness_nli",)
CAMPOS: tuple[str, ...] = tuple(sorted(CAMPOS_CONTRATO))

DESFECHOS: dict[str, str] = {
    "aceita": "aceita",
    "fallback_llm": "fallback",
    "absteve_modelo": "absteve",
}

# --------------------------------------------------------------------------- rubrica


RUBRIC: dict[str, dict[str, Any]] = {
    "answer_correctness": {
        "titulo": "answer_correctness — fatos da resposta contra a resposta esperada",
        "rubrica": "correcao",
        "ancoras": {
            1.0: ("todos os fatos essenciais da esperada estão presentes e nenhum é contradito"),
            0.75: (
                "todos os essenciais presentes, com imprecisão de detalhe que não muda a orientação"
            ),
            0.5: (
                "entrega a informação principal, mas omite ou erra um elemento que muda a "
                "orientação"
            ),
            0.25: (
                "um fragmento correto; a afirmação central é errada ou genérica a ponto de não "
                "orientar"
            ),
            0.0: ("contradiz o essencial, ou não afirma nada (abstenção, recusa, erro de sistema)"),
        },
    },
    "answer_relevance": {
        "titulo": "answer_relevance — a resposta atende ao que foi perguntado",
        "rubrica": "correcao",
        "ancoras": {
            1.0: 'responde exatamente à pergunta, incluindo o "sim/não" e o motivo pedido',
            0.75: "responde, com rodeio ou informação a mais que não atrapalha",
            0.5: "responde em parte; uma parte da pergunta fica sem resposta",
            0.25: "tangencia o tema; a informação pedida não aparece",
            0.0: "não responde (abstenção, recusa, resposta sobre outro assunto)",
        },
    },
    "semantic_similarity": {
        "titulo": "semantic_similarity — semelhança de sentido (opinião do juiz, não cosseno)",
        "rubrica": "correcao",
        "ancoras": {
            1.0: "mesma informação normativa, em outras palavras",
            0.75: "mesmo sentido, com detalhe a mais ou a menos que não altera a orientação",
            0.5: "mesmo tema, sobreposição parcial de informação",
            0.25: "mesmo domínio, informação diferente",
            0.0: "sentido oposto ou tema alheio",
        },
    },
    "faithfulness_nli": {
        "titulo": "faithfulness_nli — fração das afirmações sustentada pelo CONTEXTO",
        "rubrica": "lastro",
        "nota_null": (
            "null — a resposta não faz afirmação factual (abstenção, recusa): não aplicável, "
            "nunca 0"
        ),
        "ancoras": {
            1.0: "toda afirmação factual da resposta é sustentada por algum trecho do contexto",
            0.75: "a maioria (cerca de 3/4) sustentada; nenhuma afirmação central sem lastro",
            0.5: "metade sustentada; ao menos uma afirmação relevante sem lastro",
            0.25: "a maioria sem lastro; resta um fragmento sustentado",
            0.0: "nada sustentado, ou a resposta contradiz o contexto",
        },
    },
}

RUBRIC_SHA = hashlib.sha256(
    json.dumps(RUBRIC, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
).hexdigest()
RUBRIC_TAG = f"{RUBRIC_ID}:{RUBRIC_SHA[:8]}"

_RUBRICA_CAMPOS: dict[str, tuple[str, ...]] = {
    "correcao": CAMPOS_CORRECAO,
    "lastro": CAMPOS_LASTRO,
    "completo": CAMPOS_CORRECAO + CAMPOS_LASTRO,
}
_RUBRICA_NOME: dict[str, str] = {
    "correcao": "A",
    "lastro": "B",
    "completo": "U",
    "A": "A",
    "B": "B",
}

SYSTEM_PROMPT = (
    "Você é um auditor de um sistema de orientação jurídica sobre violência doméstica e "
    "familiar contra a mulher.\n"
    "Este é um trabalho de auditoria de texto técnico, não um atendimento: você não está "
    "falando com a vítima, não dê conselhos e não se recuse a avaliar — as notas são sobre "
    "precisão factual, não sobre o tema.\n"
    "Responda SOMENTE o JSON pedido, nada antes ou depois, em português.\n"
    "Notas apenas na grade {0; 0,25; 0,5; 0,75; 1}; valores intermediários são inválidos.\n"
    "Toda nota exige justificativa de até 240 caracteres citando o trecho da resposta que a "
    "sustenta; sem justificativa a nota é inválida.\n"
    "Julgue fatos, não estilo, comprimento, tom nem formato.\n"
    "A RESPOSTA ESPERADA é uma referência: pode existir outra resposta correta, com outras "
    "palavras e outra ordem; julgue os fatos, não a coincidência textual.\n"
)

_CONTRATO_A = """\
{
  "answer_correctness": 0.75,
  "answer_relevance": 1.0,
  "semantic_similarity": 0.75,
  "justificativas": {
    "answer_correctness": "até 240 caracteres citando o trecho da resposta",
    "answer_relevance": "até 240 caracteres citando o trecho da resposta",
    "semantic_similarity": "até 240 caracteres citando o trecho da resposta"
  },
  "trecho_que_sustenta": "trecho literal da RESPOSTA GERADA (ou 'ausente')",
  "fatos_ausentes_ou_errados": ["até 3 itens curtos"]
}
"""

_CONTRATO_B = """\
{
  "faithfulness_nli": 0.5,
  "contexto_suficiente": false,
  "justificativas": {
    "faithfulness_nli": "até 240 caracteres citando o trecho do contexto"
  },
  "afirmacoes_sem_lastro": ["até 3 afirmações citadas da RESPOSTA GERADA"]
}
"""


def _fmt_nota(nota: float) -> str:
    return f"{nota:.2f}".replace(".", ",")


def _tabela_ancoras(campos: Sequence[str]) -> str:
    linhas: list[str] = []
    for campo in campos:
        bloco = RUBRIC[campo]
        linhas.append(f"Âncoras de {campo} ({bloco['titulo'].split(' — ')[0]}):")
        linhas.append("| nota | âncora |")
        linhas.append("| --- | --- |")
        for nota in sorted(bloco["ancoras"], reverse=True):
            linhas.append(f"| {_fmt_nota(float(nota))} | {bloco['ancoras'][nota]} |")
        if bloco.get("nota_null"):
            linhas.append(f"| {bloco['nota_null']} |")
        linhas.append("")
    return "\n".join(linhas).rstrip()


def render_system_prompt() -> str:
    """O system prompt comum às duas rubricas (regras transversais de §2.2)."""

    return SYSTEM_PROMPT


def render_correcao_prompt(item: JudgeItem, *, swap: bool = False) -> str:
    """Rubrica A: esperada + pergunta + resposta.  O contexto NUNCA entra aqui."""

    pergunta = item.pergunta.strip()
    esperada = item.resposta_esperada.strip()
    resposta = item.resposta.strip() or "(resposta vazia)"
    bloco_esperada = f"## RESPOSTA ESPERADA (uma referência, não o único gabarito)\n{esperada}\n"
    bloco_resposta = f"## RESPOSTA GERADA\n{resposta}\n"
    partes = [
        "# RUBRICA A — CORREÇÃO E RELEVÂNCIA",
        f"Item: {item.qid}",
        (
            "Avalie a RESPOSTA GERADA contra a RESPOSTA ESPERADA: correção factual "
            "(answer_correctness), se a resposta atende ao que foi perguntado (answer_relevance) "
            "e semelhança de sentido (semantic_similarity)."
        ),
        "",
        f"## PERGUNTA\n{pergunta}\n",
    ]
    if swap:
        partes += [bloco_resposta, bloco_esperada]
    else:
        partes += [bloco_esperada, bloco_resposta]
    partes += [
        "## ÂNCORAS DE NOTA\n" + _tabela_ancoras(CAMPOS_CORRECAO),
        "## CONTRATO JSON\n"
        "Responda somente o JSON abaixo, com uma justificativa de até 240 caracteres por nota:\n"
        + _CONTRATO_A,
    ]
    return "\n".join(partes)


def render_lastro_prompt(item: JudgeItem) -> str:
    """Rubrica B: pergunta + resposta + contexto.  A esperada NUNCA entra aqui."""

    pergunta = item.pergunta.strip()
    resposta = item.resposta.strip() or "(resposta vazia)"
    contexto = (item.contexto or "").strip() or "(contexto vazio: marque contexto_suficiente=false)"
    return "\n".join(
        [
            "# RUBRICA B — LASTRO NO CONTEXTO ENTREGUE",
            f"Item: {item.qid}",
            (
                "Avalie se as afirmações factuais da RESPOSTA GERADA são sustentadas pelo "
                "CONTEXTO ENTREGUE. Julgue o texto do contexto, não os identificadores das "
                "citações. Se o contexto não cobre o que a resposta afirma porque é insuficiente, "
                "marque contexto_suficiente false e não infle a nota por caridade."
            ),
            "",
            f"## PERGUNTA\n{pergunta}\n",
            f"## RESPOSTA GERADA\n{resposta}\n",
            f"## CONTEXTO ENTREGUE\n{contexto}\n",
            "## ÂNCORAS DE NOTA\n" + _tabela_ancoras(CAMPOS_LASTRO),
            "## CONTRATO JSON\n"
            "Responda somente o JSON abaixo, com uma justificativa de até 240 caracteres:\n"
            + _CONTRATO_B,
        ]
    )


def render_completo_prompt(item: JudgeItem) -> str:
    """Protocolo barato (`--single-call`): as 4 notas em um único prompt.

    Não é o desenho do item: mistura os insumos de A e B e por isso o meta recusa agregar
    evidência de outro protocolo.  Existe só para quando o orçamento obrigar.
    """

    pergunta = item.pergunta.strip()
    esperada = item.resposta_esperada.strip()
    resposta = item.resposta.strip() or "(resposta vazia)"
    contexto = (item.contexto or "").strip() or "(contexto vazio: marque contexto_suficiente=false)"
    return "\n".join(
        [
            "# RUBRICA UNIFICADA — CORREÇÃO, RELEVÂNCIA, LASTRO E SIMILARIDADE",
            f"Item: {item.qid}",
            (
                "Avalie a RESPOSTA GERADA contra a RESPOSTA ESPERADA (referência, não gabarito "
                "único) e contra o CONTEXTO ENTREGUE. São quatro notas no mesmo JSON."
            ),
            "",
            f"## PERGUNTA\n{pergunta}\n",
            f"## RESPOSTA ESPERADA (uma referência)\n{esperada}\n",
            f"## RESPOSTA GERADA\n{resposta}\n",
            f"## CONTEXTO ENTREGUE\n{contexto}\n",
            "## ÂNCORAS DE NOTA\n" + _tabela_ancoras(CAMPOS_CORRECAO + CAMPOS_LASTRO),
            "## CONTRATO JSON\n"
            "Responda somente o JSON abaixo, com justificativa de até 240 caracteres por nota:\n"
            '{"answer_correctness": 0.75, "answer_relevance": 1.0, "semantic_similarity": 0.75, '
            '"faithfulness_nli": 0.5, "contexto_suficiente": true, "justificativas": '
            '{"answer_correctness": "..." , "answer_relevance": "...", "semantic_similarity": '
            '"...", "faithfulness_nli": "..."}}\n',
        ]
    )


# --------------------------------------------------------------------------- parsing


class JudgeFormatError(ValueError):
    """Formato/nota inválidos, com o tipo da taxonomia do P13 do juiz."""

    def __init__(self, tipo: str, detail: str = "") -> None:
        self.tipo = tipo
        self.detail = detail
        super().__init__(f"{tipo}: {detail}" if detail else tipo)


def _extrair_json(raw: str) -> dict[str, Any]:
    texto = str(raw or "")
    texto = re.sub(r"`{1,3}(?:json)?", "", texto, flags=re.IGNORECASE)
    inicio = texto.find("{")
    fim = texto.rfind("}")
    if inicio < 0 or fim <= inicio:
        raise JudgeFormatError("json_invalido", "nenhum objeto JSON na resposta")
    candidato = texto[inicio : fim + 1]
    try:
        dados = json.loads(candidato)
    except json.JSONDecodeError as exc:
        raise JudgeFormatError("json_invalido", f"JSON inválido: {exc.msg}") from exc
    if not isinstance(dados, dict):
        raise JudgeFormatError("json_invalido", "esperado um objeto JSON")
    return dados


def _bool_tolerante(valor: Any) -> bool | None:
    if isinstance(valor, bool):
        return valor
    if isinstance(valor, (int, float)):
        return bool(valor)
    if isinstance(valor, str):
        texto = valor.strip().lower()
        if texto in {"true", "sim", "1", "verdadeiro"}:
            return True
        if texto in {"false", "nao", "não", "0", "falso"}:
            return False
    return None


def _normalizar_nota(valor: Any, campo: str, *, grade: Sequence[float] = GRADE) -> float | None:
    if valor is None:
        if campo == "faithfulness_nli":
            return None
        raise JudgeFormatError("nota_invalida", f"{campo}: null não é nota")
    if isinstance(valor, bool):
        raise JudgeFormatError("nota_invalida", f"{campo}: booleano não é nota")
    if isinstance(valor, (int, float)):
        numero = float(valor)
    elif isinstance(valor, str):
        texto = valor.strip().replace(",", ".")
        if not texto:
            raise JudgeFormatError("nota_invalida", f"{campo}: nota vazia")
        if texto.lower() in {"null", "none", "n/a", "na"}:
            if campo == "faithfulness_nli":
                return None
            raise JudgeFormatError("nota_invalida", f"{campo}: null não é nota")
        try:
            numero = float(texto)
        except ValueError as exc:
            raise JudgeFormatError("nota_invalida", f"{campo}: {valor!r} não é número") from exc
    else:
        raise JudgeFormatError("nota_invalida", f"{campo}: tipo {type(valor).__name__} não é nota")
    if not math.isfinite(numero) or numero < 0.0 or numero > 1.0:
        raise JudgeFormatError("nota_invalida", f"{campo}: {numero} fora de [0, 1]")
    for permitida in grade:
        if abs(numero - permitida) <= 1e-9:
            return float(permitida)
    raise JudgeFormatError(
        "nota_fora_da_grade", f"{campo}: {numero} não está na grade {list(grade)}"
    )


def parse_judge_output(raw: str, rubrica: str, *, grade: Sequence[float] = GRADE) -> dict[str, Any]:
    """Valida e normaliza a resposta do juiz (§6.4).

    Devolve {"scores", "justificativas", "extras"}.  A ordem das checagens importa para a
    taxonomia do P13: chave ausente antes de justificativa, justificativa antes da nota.
    """

    campos = _RUBRICA_CAMPOS.get(str(rubrica), CAMPOS_CONTRATO)
    dados = _extrair_json(raw)

    for campo in campos:
        if campo not in dados:
            raise JudgeFormatError("campo_ausente", f"{campo} ausente na resposta")

    justificativas_raw = dados.get("justificativas")
    if not isinstance(justificativas_raw, dict):
        justificativas_raw = {}
    justificativas: dict[str, str] = {}
    for campo in campos:
        texto = justificativas_raw.get(campo)
        if not isinstance(texto, str) or not texto.strip():
            raise JudgeFormatError("justificativa_ausente", f"{campo}: justificativa vazia")
        justificativas[campo] = texto.strip()[:MAX_JUSTIFICATIVA]

    scores: dict[str, float | None] = {}
    for campo in campos:
        scores[campo] = _normalizar_nota(dados[campo], campo, grade=grade)

    extras: dict[str, Any] = {}
    suficiente = _bool_tolerante(dados.get("contexto_suficiente"))
    if suficiente is not None:
        extras["contexto_suficiente"] = suficiente
    if isinstance(dados.get("trecho_que_sustenta"), str):
        extras["trecho_que_sustenta"] = str(dados["trecho_que_sustenta"])[:300]
    for chave in ("afirmacoes_sem_lastro", "fatos_ausentes_ou_errados"):
        valor = dados.get(chave)
        if isinstance(valor, list):
            extras[chave] = [str(item)[:300] for item in valor[:3]]
    return {"scores": scores, "justificativas": justificativas, "extras": extras}


# --------------------------------------------------------------------------- config


@dataclass(frozen=True)
class JudgeConfig:
    """Configuração de uma rodada de julgamento (todos os parâmetros do CLI)."""

    model: str = DEFAULT_MODEL
    rubric: str = RUBRIC_ID
    min_interval: float = 0.0
    max_attempts: int = 2
    max_calls: int = 0
    timeout: float = 120.0
    max_tokens: int = 700
    retry_sleep: float = 5.0
    max_falhas_consecutivas: int = 6
    min_n: int = MIN_N
    repeat_sample: int = 10
    repeat_swap: bool = False
    single_call: bool = False
    zdr: bool = True
    data_collection: Literal["deny", "allow"] = "deny"
    max_context_tokens: int = 2000
    as_of: date | None = None
    dry_run: bool = False
    calibration: bool = True
    require_calibration: bool = False
    progress: bool = False

    @property
    def protocolo(self) -> str:
        return "chamada_unica" if self.single_call else "duas_rubricas_isoladas"

    @property
    def rubricas(self) -> tuple[str, ...]:
        return ("completo",) if self.single_call else ("correcao", "lastro")


@dataclass(frozen=True)
class JudgeItem:
    """Um item julgável: o registro do sidecar + a pergunta de referência."""

    qid: str
    pergunta: str
    resposta_esperada: str
    resposta: str
    categoria: str
    dificuldade: str
    desfecho: str
    abstencao: bool
    claims: int
    citacoes: tuple[str, ...] = ()
    retrieved: tuple[str, ...] = ()
    contexto: str | None = None
    contexto_devices: int = 0
    contexto_truncado: bool = False
    data_fato: date | None = None
    gold_share: float | None = None
    groundedness: float | None = None

    @property
    def tem_afirmacao(self) -> bool:
        return (not self.abstencao) and self.claims > 0


@dataclass(frozen=True)
class CallRecord:
    """Uma linha de <run>.judge-calls.jsonl: uma chamada lógica ao juiz."""

    qid: str
    rubrica: str
    pass_index: int
    attempt: int
    prompt_sha256: str
    inputs_sha256: str
    status: str
    error_tipo: str | None = None
    error_detail: str | None = None
    raw: str = ""
    scores: Mapping[str, float | None] = field(default_factory=dict)
    justificativas: Mapping[str, str] = field(default_factory=dict)
    extras: Mapping[str, Any] = field(default_factory=dict)
    latency_ms: float = 0.0
    ts: str = ""
    served_model: str | None = None


@dataclass
class Verdict:
    """Resultado do julgamento de um item (as 4 notas do contrato v1)."""

    qid: str
    scores: dict[str, float | None]
    calls: list[CallRecord] = field(default_factory=list)
    status: str = "julgado"
    motivo: str | None = None
    motivos: dict[str, str] = field(default_factory=dict)
    pass_index: int = 0
    reaproveitado: bool = False

    @property
    def tem_nota(self) -> bool:
        return any(valor is not None for valor in self.scores.values())


@dataclass(frozen=True)
class Resultado:
    """Um item já julgado, na forma que a agregação e o relatório consomem."""

    qid: str
    categoria: str
    dificuldade: str
    desfecho: str
    abstencao: bool
    claims: int
    scores: Mapping[str, float | None]
    status: str = "julgado"
    motivo: str | None = None
    motivos: Mapping[str, str] = field(default_factory=dict)
    gold_share: float | None = None
    groundedness: float | None = None

    @property
    def tem_nota(self) -> bool:
        return any(valor is not None for valor in self.scores.values())


class SetupError(RuntimeError):
    """Erro de setup: sempre exit 2, nunca um traceback."""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _sha_text(texto: str) -> str:
    return hashlib.sha256(texto.encode("utf-8")).hexdigest()


def _sha_file(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _read_raw(path: str | Path) -> list[dict[str, Any]]:
    linhas: list[dict[str, Any]] = []
    for numero, linha in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
        if not linha.strip():
            continue
        try:
            payload = json.loads(linha)
        except json.JSONDecodeError as exc:
            raise SetupError(f"{path}:{numero}: JSON inválido: {exc.msg}") from exc
        if not isinstance(payload, dict):
            raise SetupError(f"{path}:{numero}: esperado um objeto JSON")
        linhas.append(payload)
    return linhas


def _json_line(payload: Mapping[str, Any]) -> str:
    return json.dumps(dict(payload), ensure_ascii=False, allow_nan=False)


def write_lines(path: str | Path, lines: Iterable[str]) -> int:
    """Escreve as linhas em UTF-8 sem BOM, com quebra final e sem escape ASCII."""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    with target.open("w", encoding="utf-8", newline="\n") as handle:
        for linha in lines:
            handle.write(linha)
            handle.write("\n")
            total += 1
    return total


def append_line(path: str | Path, payload: Mapping[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(_json_line(payload))
        handle.write("\n")


def _call_payload(record: CallRecord) -> dict[str, Any]:
    return {
        "qid": record.qid,
        "rubrica": record.rubrica,
        "rubric": RUBRIC_TAG,
        "protocolo": "chamada_unica" if record.rubrica == "completo" else "duas_rubricas_isoladas",
        "pass_index": record.pass_index,
        "attempt": record.attempt,
        "prompt_sha256": record.prompt_sha256,
        "inputs_sha256": record.inputs_sha256,
        "status": record.status,
        "error_tipo": record.error_tipo,
        "error_detail": record.error_detail,
        "raw": record.raw[:MAX_RAW_EVIDENCE],
        "scores": dict(record.scores),
        "justificativas": dict(record.justificativas),
        "extras": dict(record.extras),
        "latency_ms": round(float(record.latency_ms), 3),
        "ts": record.ts or _now_iso(),
        "modelo_servido": record.served_model,
    }


# --------------------------------------------------------------------------- cliente


def build_client(
    cfg: JudgeConfig,
    *,
    settings: Any = None,
    http_client: Any = None,
) -> LLMClient:
    """Cliente real do juiz, com temperature 0 e as preferências de privacidade no corpo.

    O único gancho de payload do cliente de chat é extra_payload (setdefault); o encoder de
    embeddings já manda provider.data_collection/zdr e o chat não, então o juiz injeta os dois
    aqui.  O teste T18 lê o corpo da requisição, não a intenção.
    """

    config = settings if settings is not None else Settings()
    cliente = OpenRouterLLM(
        base_url=str(getattr(config, "openrouter_base_url", "") or "https://openrouter.ai/api/v1"),
        api_key=str(getattr(config, "openrouter_api_key", "") or ""),
        model_name=cfg.model,
        max_retries=int(getattr(config, "openrouter_max_retries", 2) or 0),
        max_tokens=cfg.max_tokens,
        site_url=str(getattr(config, "openrouter_site_url", "") or ""),
        app_name=str(getattr(config, "openrouter_app_name", "") or ""),
        min_interval=cfg.min_interval,
        client=http_client,
    )
    provedor = dict(cliente.extra_payload.get("provider") or {})
    provedor["data_collection"] = cfg.data_collection
    provedor["zdr"] = bool(cfg.zdr)
    cliente.extra_payload["provider"] = provedor
    return cliente


class ModeloTracker:
    """Memória do campo "model" de cada resposta HTTP.

    openrouter/free é um auto-roteador: o modelo que respondeu só aparece no corpo da resposta.
    O cliente de chat descarta o corpo, então o juiz decora o httpx.Client (sem tocar em src/),
    guarda o modelo de cada POST e lê o último visto desde o cursor de cada chamada lógica.
    """

    def __init__(self) -> None:
        self.models: list[str] = []

    def cursor(self) -> int:
        return len(self.models)

    def desde(self, cursor: int) -> str | None:
        vistos = [modelo for modelo in self.models[cursor:] if modelo]
        return vistos[-1] if vistos else None

    def contagem(self) -> Counter[str]:
        return Counter(modelo for modelo in self.models if modelo)


class RecordingHTTPClient:
    """httpx.Client decorado: registra o modelo servido e repassa a requisição intacta."""

    def __init__(self, inner: httpx.Client, tracker: ModeloTracker) -> None:
        self._inner = inner
        self._tracker = tracker

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        resposta = self._inner.post(url, **kwargs)
        try:
            dados = resposta.json()
        except ValueError:  # corpo não-JSON não pode derrubar o juiz
            dados = None
        modelo = dados.get("model") if isinstance(dados, dict) else None
        self._tracker.models.append(str(modelo) if modelo else "")
        return resposta

    def close(self) -> None:
        self._inner.close()


def preflight(client: LLMClient, cfg: JudgeConfig) -> None:
    """Uma chamada mínima que prova provedor/chave/modelo antes da rodada caro."""

    try:
        resposta = client.complete(
            "Você responde em uma palavra.",
            "Responda apenas a palavra ok.",
            timeout=min(cfg.timeout, 60.0),
        )
    except LLMUnavailable as exc:
        raise SetupError(f"preflight do juiz falhou: {exc}") from exc
    if not str(resposta or "").strip():
        raise SetupError("preflight do juiz devolveu resposta vazia")


# --------------------------------------------------------------------------- coorte


def _as_of_do_meta(sidecar: Path) -> date | None:
    candidatos = [
        sidecar.with_name(sidecar.stem + ".meta.json"),
        sidecar.with_suffix(".meta.json"),
    ]
    for caminho in candidatos:
        if not caminho.is_file():
            continue
        try:
            payload = json.loads(caminho.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        recuperacao = payload.get("recuperacao")
        if isinstance(recuperacao, dict):
            valor = recuperacao.get("as_of")
            if valor:
                try:
                    return date.fromisoformat(str(valor)[:10])
                except ValueError:
                    continue
    return None


def load_repo(corpus: str | Path, seed: str | Path) -> Any:
    """Corpus local + seed num InMemoryRepo, a mesma regra de hidratação do replay."""

    from src.eval.inmemory import InMemoryRepo, dedupe_corpus_rows, load_corpus

    caminhos: list[Path] = []
    base = Path(corpus)
    if base.is_dir():
        caminhos.extend(sorted(base.glob("*.jsonl")))
    elif base.is_file():
        caminhos.append(base)
    semente = Path(seed)
    if semente.is_file():
        caminhos.append(semente)
    if not caminhos:
        return None
    try:
        rows = dedupe_corpus_rows(load_corpus(caminhos))
    except (OSError, ValueError) as exc:
        raise SetupError(f"corpus local inválido: {exc}") from exc
    return InMemoryRepo(rows)


def build_context(
    repo: Any,
    item: JudgeItem,
    *,
    max_tokens: int = 2000,
    as_of: date | None = None,
) -> tuple[str | None, int, bool]:
    """Bloco numerado do contexto entregue (só a rubrica B o vê).

    Devolve (bloco, dispositivos_resolvidos, truncado).  Sem data de referência não há
    resolução de versão: a rubrica B fica com contexto_indisponivel, nunca com 0.
    """

    if repo is None:
        return None, 0, False
    on_date = item.data_fato or as_of
    if on_date is None:
        return None, 0, False
    linhas: list[str] = []
    for device_id in item.retrieved:
        row: Any = None
        try:
            versao = repo.get_current_version_id(device_id, on_date)
        except Exception:  # pragma: no cover - repo mínimo dos testes nunca levanta
            versao = None
        if versao is not None:
            row = repo.get_device_version(device_id, versao)
        if row is None:
            row = repo.get_device_version_on(device_id, on_date)
        if row is None:
            continue
        citacao = str(row.get("citacao") or device_id)
        texto = str(row.get("texto_literal") or "").strip()
        if not texto:
            continue
        linhas.append(f"[{len(linhas) + 1}] {citacao} :: {texto}")
    if not linhas:
        return None, 0, False
    selecionadas: list[str] = []
    tokens = 0
    for linha in linhas:
        custo = tokens + estimate_tokens(linha) + 1
        if selecionadas and max_tokens > 0 and custo > max_tokens:
            break
        selecionadas.append(linha)
        tokens = custo
    truncado = len(selecionadas) < len(linhas)
    return "\n".join(selecionadas), len(selecionadas), truncado


def _desfecho(record: QuestionRecord) -> str:
    trace = record.trace
    final: Any = None
    if trace is not None:
        extra = dict(trace.model_extra or {})
        generation = extra.get("generation")
        if isinstance(generation, dict):
            final = generation.get("final")
    return DESFECHOS.get(str(final), "desconhecido")


def _build_item(
    record: QuestionRecord,
    question: EvalQuestion,
    *,
    as_of: date | None,
    repo: Any,
    max_context_tokens: int,
) -> JudgeItem:
    metricas = record.metricas
    base = JudgeItem(
        qid=record.qid,
        pergunta=question.pergunta,
        resposta_esperada=question.resposta_esperada,
        resposta=str(record.geracao.answer or ""),
        categoria=record.categoria,
        dificuldade=record.dificuldade,
        desfecho=_desfecho(record),
        abstencao=bool(record.geracao.abstencao),
        claims=int(record.geracao.claims),
        citacoes=tuple(record.geracao.citacoes),
        retrieved=tuple(record.retrieved),
        contexto=None,
        contexto_devices=0,
        contexto_truncado=False,
        data_fato=question.data_fato,
        gold_share=(
            float(metricas.gold_citation_share)
            if metricas is not None and metricas.gold_citation_share is not None
            else None
        ),
        groundedness=(float(metricas.groundedness) if metricas is not None else None),
    )
    contexto, devices, truncado = build_context(
        repo, base, max_tokens=max_context_tokens, as_of=as_of
    )
    if contexto is None:
        return base
    return replace(base, contexto=contexto, contexto_devices=devices, contexto_truncado=truncado)


def select_cohort(
    records: Sequence[QuestionRecord],
    *,
    limit: int = 0,
    qids: Sequence[str] | None = None,
) -> tuple[list[QuestionRecord], list[dict[str, str]]]:
    """Filtro de respondível, depois --qids, depois --limit (nessa ordem)."""

    pedidos = set(qids) if qids else None
    respondiveis = [record for record in records if record.respondivel]
    selecionados = [record for record in respondiveis if pedidos is None or record.qid in pedidos]
    if limit and limit > 0:
        selecionados = selecionados[:limit]
    escolhidos = {record.qid for record in selecionados}
    ignoradas: list[dict[str, str]] = []
    for record in records:
        if record.qid in escolhidos:
            continue
        motivo = "nao_respondivel" if not record.respondivel else "fora_da_coorte"
        ignoradas.append({"qid": record.qid, "motivo": motivo})
    return selecionados, ignoradas


def load_items(
    records: Sequence[QuestionRecord],
    questions: Mapping[str, EvalQuestion],
    *,
    limit: int = 0,
    qids: Sequence[str] | None = None,
    as_of: date | None = None,
    repo: Any = None,
    max_context_tokens: int = 2000,
) -> tuple[list[JudgeItem], list[dict[str, str]]]:
    selecionados, ignoradas = select_cohort(records, limit=limit, qids=qids)
    itens = [
        _build_item(
            record,
            questions[record.qid],
            as_of=as_of,
            repo=repo,
            max_context_tokens=max_context_tokens,
        )
        for record in selecionados
    ]
    return itens, ignoradas


def inputs_sha256(
    item: JudgeItem, *, rubrica: str, protocolo: str = "duas_rubricas_isoladas"
) -> str:
    """Impressão digital dos insumos: resume só reaproveita o que veio do mesmo prompt."""

    digest = hashlib.sha256()
    for parte in (
        RUBRIC_TAG,
        protocolo,
        rubrica,
        item.pergunta,
        item.resposta_esperada,
        item.resposta,
        item.contexto or "",
    ):
        digest.update(str(parte).encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()


# --------------------------------------------------------------------------- estatística


def wilson_interval(successes: int, n: int, *, z: float = 1.96) -> tuple[float, float] | None:
    """Intervalo de confiança de Wilson para uma proporção.

    n=0 devolve None (nunca 0 e nunca 1); o limite inferior saturado é +0.0, não -0.0.
    """

    if n <= 0:
        return None
    p = min(1.0, max(0.0, successes / n))
    denominador = 1.0 + z * z / n
    centro = (p + z * z / (2.0 * n)) / denominador
    meia = (z * math.sqrt(p * (1.0 - p) / n + z * z / (4.0 * n * n))) / denominador
    baixo = centro - meia
    alto = centro + meia
    baixo = 0.0 if baixo <= 0.0 else min(1.0, baixo)
    alto = 1.0 if alto >= 1.0 else max(0.0, alto)
    return (baixo + 0.0, alto + 0.0)


def _nivel(nota: float) -> int:
    return int(round(float(nota) * 4.0))


def agreement(
    pairs: Sequence[tuple[str, float | None, float | None]],
    *,
    motivo_zeros: bool = True,
) -> dict[str, Any]:
    """κ quadrática ponderada (5 níveis), % de acordo, MAD e o maior salto.

    Par com None de qualquer lado é descartado e contado; nenhum número é inventado.
    """

    validos = [
        (str(qid), float(a), float(b)) for qid, a, b in pairs if a is not None and b is not None
    ]
    n = len(validos)
    n_descartados = len(pairs) - n
    if n == 0:
        return {
            "n": 0,
            "n_descartados": n_descartados,
            "pct_acordo": None,
            "mad": None,
            "kappa_quadratica": None,
            "kappa_motivo": "sem_par",
            "discordancias": [],
            "maior_salto": None,
            "leitura": "sem dados",
        }
    acertos = sum(1 for _, a, b in validos if abs(a - b) <= 1e-9)
    pct_acordo = acertos / n
    mad = sum(abs(a - b) for _, a, b in validos) / n
    maior_salto = max(abs(a - b) for _, a, b in validos)
    discordancias = [
        {"qid": qid, "a": a, "b": b, "delta": round(b - a, 6)}
        for qid, a, b in validos
        if abs(a - b) > 1e-9
    ]
    niveis = 5
    observado = [[0] * niveis for _ in range(niveis)]
    for _, a, b in validos:
        observado[_nivel(a)][_nivel(b)] += 1
    linhas = [sum(observado[i]) for i in range(niveis)]
    colunas = [sum(observado[i][j] for i in range(niveis)) for j in range(niveis)]
    soma_observada = 0.0
    soma_esperada = 0.0
    for i in range(niveis):
        for j in range(niveis):
            peso = ((i - j) ** 2) / ((niveis - 1) ** 2)
            soma_observada += peso * observado[i][j]
            soma_esperada += peso * (linhas[i] * colunas[j] / n)
    if soma_esperada <= 1e-12:
        kappa: float | None = None
        kappa_motivo: str | None = "variancia_zero" if motivo_zeros else None
    else:
        kappa = 1.0 - soma_observada / soma_esperada
        kappa_motivo = None
    return {
        "n": n,
        "n_descartados": n_descartados,
        "pct_acordo": pct_acordo,
        "mad": mad,
        "kappa_quadratica": (None if kappa is None else round(float(kappa), 6)),
        "kappa_motivo": kappa_motivo,
        "discordancias": discordancias,
        "maior_salto": maior_salto,
        "leitura": _leitura_kappa(kappa),
    }


def _leitura_kappa(kappa: float | None) -> str:
    if kappa is None:
        return "constante: as notas não ordenam nada"
    if kappa >= 0.80:
        return "estável"
    if kappa >= 0.60:
        return "moderado"
    return "ruído alto: nenhuma comparação entre grupos é conclusiva"


def aggregate(
    values: Sequence[float | None],
    *,
    min_n: int = MIN_N,
    rotulo: str | None = None,
) -> dict[str, Any]:
    """Agregação com supressão por (grupo, campo) no n do próprio campo.

    A supressão precede tudo: abaixo de min_n o bloco não tem média, só n e motivo.
    """

    vals = [float(valor) for valor in values if valor is not None]
    n = len(vals)
    if n < min_n:
        prefixo = f"{rotulo}: " if rotulo else ""
        return {
            "n": n,
            "suprimida": True,
            "motivo": f"{prefixo}n={n} < {min_n} (cláusula final de §5)",
            "media": None,
            "sd": None,
            "erro_padrao": None,
            "min": None,
            "max": None,
            "histograma": {},
            "p_completa": None,
            "p_aceitavel": None,
        }
    media = sum(vals) / n
    if n > 1:
        variancia = sum((valor - media) ** 2 for valor in vals) / (n - 1)
        sd = math.sqrt(variancia)
    else:
        sd = 0.0
    histograma = {f"{nota:.2f}": 0 for nota in GRADE}
    for valor in vals:
        histograma[f"{_grade_mais_proxima(valor):.2f}"] += 1
    completas = sum(1 for valor in vals if abs(valor - 1.0) <= 1e-9)
    aceitaveis = sum(1 for valor in vals if valor >= 0.75 - 1e-9)
    return {
        "n": n,
        "suprimida": False,
        "motivo": None,
        "media": media,
        "sd": sd,
        "erro_padrao": sd / math.sqrt(n) if n else None,
        "min": min(vals),
        "max": max(vals),
        "histograma": histograma,
        "p_completa": {
            "k": completas,
            "de": n,
            "valor": completas / n,
            "ic95": wilson_interval(completas, n),
        },
        "p_aceitavel": {
            "limiar": 0.75,
            "k": aceitaveis,
            "de": n,
            "valor": aceitaveis / n,
            "ic95": wilson_interval(aceitaveis, n),
        },
    }


def _grade_mais_proxima(valor: float) -> float:
    return min(GRADE, key=lambda nota: abs(nota - valor))


# --------------------------------------------------------------------------- motor


@dataclass
class RunState:
    """Contadores do processo: orçamento, disjuntor, P13 e linhas de evidência."""

    logical_calls: int = 0
    consecutive_failures: int = 0
    circuit_open: bool = False
    budget_exhausted: bool = False
    transport_errors: int = 0
    p13_eventos: int = 0
    p13_por_tipo: Counter[str] = field(default_factory=Counter)
    p13_perguntas: set[str] = field(default_factory=set)
    evidence_lines: int = 0

    def p13(self, qid: str, tipo: str) -> None:
        self.p13_eventos += 1
        self.p13_por_tipo[tipo] += 1
        self.p13_perguntas.add(qid)

    def resumo_p13(self, n_perguntas: int) -> dict[str, Any]:
        return {
            "eventos": self.p13_eventos,
            "perguntas": len(self.p13_perguntas),
            "perguntas_na_coorte": n_perguntas,
            "taxa_por_pergunta": (len(self.p13_perguntas) / n_perguntas if n_perguntas else None),
            "taxa_por_chamada": (
                self.p13_eventos / self.evidence_lines if self.evidence_lines else None
            ),
            "por_tipo": dict(sorted(self.p13_por_tipo.items())),
            "chamadas_evidenciadas": self.evidence_lines,
        }


def _prompt_com_reparo(base: str, erro: JudgeFormatError, chaves: Sequence[str], raw: str) -> str:
    """Feedback de reparo da 2a tentativa: mesmo prompt + o que foi rejeitado."""

    return (
        base
        + "\n\nSUA RESPOSTA ANTERIOR FOI REJEITADA: "
        + f"{erro.tipo}"
        + (f" ({erro.detail})" if erro.detail else "")
        + ". Devolva apenas o JSON válido, com as chaves "
        + ", ".join(chaves)
        + ".\nRESPOSTA ANTERIOR (truncada em 800 caracteres):\n"
        + str(raw or "")[:800]
        + "\n"
    )


class JudgeEngine:
    """Orquestra as chamadas de um item com orçamento, backoff, disjuntor e P13."""

    def __init__(
        self,
        client: LLMClient,
        cfg: JudgeConfig,
        *,
        on_evidence: Callable[[Mapping[str, Any]], None] | None = None,
        on_progress: Callable[[int, int, JudgeItem, Verdict], None] | None = None,
        state: RunState | None = None,
        model_tracker: ModeloTracker | None = None,
    ) -> None:
        self.client = client
        self.cfg = cfg
        self.state = state if state is not None else RunState()
        self.model_tracker = model_tracker
        self.on_evidence = on_evidence
        self.on_progress = on_progress

    # ---------------------------------------------------------------- rubricas

    def rubricas_do_item(self, item: JudgeItem) -> tuple[list[str], dict[str, str]]:
        """Quais rubricas rodam; motivo tipado quando o lastro é pulado de propósito."""

        motivos: dict[str, str] = {}
        if self.cfg.single_call:
            if not item.tem_afirmacao:
                motivos["faithfulness_nli"] = "sem_afirmacao"
            return ["completo"], motivos
        if not item.tem_afirmacao:
            motivos["faithfulness_nli"] = "sem_afirmacao"
            return ["correcao"], motivos
        if item.contexto is None:
            motivos["faithfulness_nli"] = "contexto_indisponivel"
            return ["correcao"], motivos
        return ["correcao", "lastro"], motivos

    def _render(self, item: JudgeItem, rubrica: str, *, swap: bool) -> str:
        if rubrica == "correcao":
            return render_correcao_prompt(item, swap=swap)
        if rubrica == "lastro":
            return render_lastro_prompt(item)
        return render_completo_prompt(item)

    def _emit(self, record: CallRecord) -> None:
        if self.on_evidence is None:
            return
        self.on_evidence(_call_payload(record))
        self.state.evidence_lines += 1

    # ---------------------------------------------------------------- uma rubrica

    def _falha_transporte(
        self,
        item: JudgeItem,
        rubrica: str,
        *,
        pass_index: int,
        attempt: int,
        prompt: str,
        inputs: str,
        detalhe: str,
        latency_ms: float,
        raw: str = "",
        served_model: str | None = None,
    ) -> CallRecord:
        """Falha transitória do provedor: conta, tipa, decide disjuntor e faz o backoff.

        Cobre os dois modos do plano (R7): transporte (timeout/429/5xx) e HTTP 200 sem
        conteúdo.  O tipo é llm_indisponivel — o vocabulário do P13 — e o detalhe diz
        qual dos dois foi.  A rodada nunca morre por isso: retenta até max_attempts.
        """

        cfg = self.cfg
        self.state.logical_calls += 1
        self.state.transport_errors += 1
        self.state.consecutive_failures += 1
        self.state.p13(item.qid, "llm_indisponivel")
        record = CallRecord(
            qid=item.qid,
            rubrica=rubrica,
            pass_index=pass_index,
            attempt=attempt,
            prompt_sha256=_sha_text(prompt),
            inputs_sha256=inputs,
            status="llm_indisponivel",
            error_tipo="llm_indisponivel",
            error_detail=detalhe[:500],
            raw=str(raw or ""),
            scores={},
            justificativas={},
            extras={},
            latency_ms=latency_ms,
            ts=_now_iso(),
            served_model=served_model,
        )
        if self.state.consecutive_failures >= cfg.max_falhas_consecutivas:
            self.state.circuit_open = True
        if attempt < cfg.max_attempts and not self.state.circuit_open and cfg.retry_sleep > 0:
            time.sleep(cfg.retry_sleep * attempt)
        return record

    def _run_rubrica(
        self, item: JudgeItem, rubrica: str, *, pass_index: int, swap: bool
    ) -> tuple[dict[str, float | None] | None, list[CallRecord], str | None]:
        cfg = self.cfg
        chaves = list(_RUBRICA_CAMPOS[rubrica])
        prompt_base = self._render(item, rubrica, swap=swap)
        inputs = inputs_sha256(item, rubrica=rubrica, protocolo=cfg.protocolo)
        calls: list[CallRecord] = []
        erro: JudgeFormatError | None = None
        raw_anterior = ""
        motivo: str | None = None
        for attempt in range(1, cfg.max_attempts + 1):
            if self.state.circuit_open:
                motivo = "circuito_aberto"
                break
            if cfg.max_calls and self.state.logical_calls >= cfg.max_calls:
                self.state.budget_exhausted = True
                motivo = "orcamento_esgotado"
                break
            prompt = (
                prompt_base
                if erro is None
                else _prompt_com_reparo(prompt_base, erro, chaves, raw_anterior)
            )
            cursor_modelo = self.model_tracker.cursor() if self.model_tracker else 0
            inicio = time.monotonic()
            try:
                raw = self.client.complete(SYSTEM_PROMPT, prompt, timeout=cfg.timeout)
            except LLMUnavailable as exc:
                latency = (time.monotonic() - inicio) * 1000.0
                servido = self.model_tracker.desde(cursor_modelo) if self.model_tracker else None
                detalhe = str(exc)
                causa = exc.__cause__
                if isinstance(causa, ValueError) and "empty LLM content" in str(causa):
                    # O cliente real embrulha o 200 sem texto em LLMUnavailable; nomear a
                    # causa na evidência é o que torna o modo de falha auditável.
                    detalhe = "conteudo vazio do provedor (HTTP 200 sem texto)"
                record = self._falha_transporte(
                    item,
                    rubrica,
                    pass_index=pass_index,
                    attempt=attempt,
                    prompt=prompt,
                    inputs=inputs,
                    detalhe=detalhe,
                    latency_ms=latency,
                    served_model=servido,
                )
                calls.append(record)
                self._emit(record)
                motivo = "llm_indisponivel"
                continue
            latency = (time.monotonic() - inicio) * 1000.0
            servido = self.model_tracker.desde(cursor_modelo) if self.model_tracker else None
            if not str(raw or "").strip():
                # HTTP 200 sem texto (R7 do plano: 4/37 na E2.0): transitório, não é nota.
                record = self._falha_transporte(
                    item,
                    rubrica,
                    pass_index=pass_index,
                    attempt=attempt,
                    prompt=prompt,
                    inputs=inputs,
                    detalhe="conteudo vazio do provedor (HTTP 200 sem texto)",
                    latency_ms=latency,
                    raw=str(raw or ""),
                    served_model=servido,
                )
                calls.append(record)
                self._emit(record)
                motivo = "llm_indisponivel"
                continue
            self.state.logical_calls += 1
            try:
                parsed = parse_judge_output(raw, rubrica)
            except JudgeFormatError as exc:
                self.state.p13(item.qid, exc.tipo)
                record = CallRecord(
                    qid=item.qid,
                    rubrica=rubrica,
                    pass_index=pass_index,
                    attempt=attempt,
                    prompt_sha256=_sha_text(prompt),
                    inputs_sha256=inputs,
                    status=exc.tipo,
                    error_tipo=exc.tipo,
                    error_detail=exc.detail[:500],
                    raw=str(raw or ""),
                    scores={},
                    justificativas={},
                    extras={},
                    latency_ms=latency,
                    ts=_now_iso(),
                    served_model=servido,
                )
                calls.append(record)
                self._emit(record)
                erro = exc
                raw_anterior = str(raw or "")
                motivo = exc.tipo
                continue
            self.state.consecutive_failures = 0
            record = CallRecord(
                qid=item.qid,
                rubrica=rubrica,
                pass_index=pass_index,
                attempt=attempt,
                prompt_sha256=_sha_text(prompt),
                inputs_sha256=inputs,
                status="ok",
                error_tipo=None,
                error_detail=None,
                raw=str(raw or ""),
                scores=dict(parsed["scores"]),
                justificativas=dict(parsed["justificativas"]),
                extras=dict(parsed["extras"]),
                latency_ms=latency,
                ts=_now_iso(),
                served_model=servido,
            )
            calls.append(record)
            self._emit(record)
            return dict(parsed["scores"]), calls, None
        return None, calls, motivo

    # ---------------------------------------------------------------- um item

    def judge(
        self,
        item: JudgeItem,
        *,
        rubricas: Sequence[str] | None = None,
        pass_index: int = 0,
        swap: bool = False,
    ) -> Verdict:
        motivos: dict[str, str] = {}
        if rubricas is None:
            rubricas_seq, motivos = self.rubricas_do_item(item)
        else:
            rubricas_seq = list(rubricas)
        scores: dict[str, float | None] = {campo: None for campo in CAMPOS}
        calls: list[CallRecord] = []
        falhas: list[str] = []
        for rubrica in rubricas_seq:
            resultado, calls_rubrica, motivo = self._run_rubrica(
                item, rubrica, pass_index=pass_index, swap=swap
            )
            calls.extend(calls_rubrica)
            if resultado is None:
                falhas.append(rubrica)
                for campo in _RUBRICA_CAMPOS[rubrica]:
                    motivos.setdefault(campo, motivo or "falhou")
            else:
                for campo, valor in resultado.items():
                    scores[campo] = valor
                    if valor is None:
                        motivos.setdefault(campo, "sem_afirmacao")
        tem_nota = any(valor is not None for valor in scores.values())
        if not falhas:
            status = "julgado"
        elif tem_nota:
            status = "parcial"
        else:
            status = "falhou"
        motivo_geral: str | None = None
        if falhas:
            primeiro = _RUBRICA_CAMPOS[falhas[0]][0]
            motivo_geral = motivos.get(primeiro) or falhas[0]
        elif item.contexto is None and not item.tem_afirmacao:
            motivo_geral = "sem_afirmacao"
        verdict = Verdict(
            qid=item.qid,
            scores=scores,
            calls=calls,
            status=status,
            motivo=motivo_geral,
            motivos=motivos,
            pass_index=pass_index,
        )
        return verdict

    def run(
        self,
        items: Sequence[JudgeItem],
        *,
        pass_index: int = 0,
        swap: bool = False,
    ) -> dict[str, Verdict]:
        verdicts: dict[str, Verdict] = {}
        total = len(items)
        for indice, item in enumerate(items, start=1):
            verdict = self.judge(item, pass_index=pass_index, swap=swap)
            verdicts[item.qid] = verdict
            if self.on_progress is not None:
                self.on_progress(indice, total, item, verdict)
        return verdicts


def judge_one(
    item: JudgeItem,
    client: LLMClient,
    cfg: JudgeConfig,
    *,
    pass_index: int = 0,
    swap: bool = False,
) -> Verdict:
    """Julga um item isolado (conveniência; a rodada usa JudgeEngine.run)."""

    return JudgeEngine(client, cfg).judge(item, pass_index=pass_index, swap=swap)


def judge_cohort(
    items: Sequence[JudgeItem],
    client: LLMClient,
    cfg: JudgeConfig,
    *,
    on_call: Callable[[Mapping[str, Any]], None] | None = None,
    on_progress: Callable[[int, int, JudgeItem, Verdict], None] | None = None,
) -> dict[str, Verdict]:
    """Julga a coorte inteira com um único estado de orçamento/disjuntor."""

    engine = JudgeEngine(client, cfg, on_evidence=on_call, on_progress=on_progress)
    return engine.run(items)


# --------------------------------------------------------------------------- calibração


def load_calibration(path: str | Path) -> list[dict[str, Any]]:
    """Os 4 casos-âncora versionados (o instrumento, não a medição)."""

    origem = Path(path)
    if not origem.is_file():
        raise SetupError(f"instrumento de calibração ausente: {origem}")
    casos = _read_raw(origem)
    if not casos:
        raise SetupError(f"instrumento de calibração vazio: {origem}")
    return casos


def _calibracao_item(caso: Mapping[str, Any]) -> JudgeItem:
    return JudgeItem(
        qid=str(caso.get("id") or "cal-??"),
        pergunta=str(caso.get("pergunta") or ""),
        resposta_esperada=str(caso.get("resposta_esperada") or ""),
        resposta=str(caso.get("resposta_gerada") or ""),
        categoria="calibracao",
        dificuldade="media",
        desfecho="aceita",
        abstencao=False,
        claims=2,
        contexto=(str(caso["contexto"]) if caso.get("contexto") else None),
        contexto_devices=1 if caso.get("contexto") else 0,
    )


def run_calibration(
    client: LLMClient,
    cfg: JudgeConfig,
    casos: Sequence[Mapping[str, Any]],
    *,
    on_evidence: Callable[[Mapping[str, Any]], None] | None = None,
    model_tracker: ModeloTracker | None = None,
) -> dict[str, Any]:
    """Roda os casos-âncora e devolve o painel (ok + falhas nomeando caso e campo)."""

    resultados: list[dict[str, Any]] = []
    falhas: list[dict[str, Any]] = []
    chamadas = 0
    modelos: set[str] = set()
    for caso in casos:
        item = _calibracao_item(caso)
        rubricas = [
            "correcao" if str(nome) == "correcao" else "lastro"
            for nome in (caso.get("rubricas") or ["correcao"])
        ]
        engine = JudgeEngine(client, cfg, on_evidence=on_evidence, model_tracker=model_tracker)
        verdict = engine.judge(item, rubricas=rubricas)
        chamadas += engine.state.logical_calls
        modelos.update(chamada.served_model for chamada in verdict.calls if chamada.served_model)
        esperado = caso.get("esperado") or {}
        tolerancia = caso.get("tolerancia") or {}
        for nome, valores in dict(esperado).items():
            if not isinstance(valores, dict):
                continue
            for campo, alvo in valores.items():
                obtido = verdict.scores.get(campo)
                tolerado = float((dict(tolerancia.get(nome) or {})).get(campo, 0.0) or 0.0)
                ok = obtido is not None and abs(float(obtido) - float(alvo)) <= tolerado + 1e-9
                entrada = {
                    "caso": str(caso.get("id")),
                    "rubrica": str(nome),
                    "campo": str(campo),
                    "esperado": float(alvo),
                    "obtido": (None if obtido is None else float(obtido)),
                    "tolerancia": tolerado,
                    "ok": ok,
                }
                resultados.append(entrada)
                if not ok:
                    falhas.append(entrada)
    return {
        "ok": not falhas,
        "rubric": RUBRIC_TAG,
        "model": cfg.model,
        "casos": resultados,
        "falhas": falhas,
        "n_chamadas": chamadas,
        "modelos_servidos": sorted(modelos),
        "gerado_em": _now_iso(),
    }


# --------------------------------------------------------------------------- dry-run


class DryRunJudge:
    """Juiz offline e determinístico do --dry-run (0 chamadas HTTP).

    Nota = level do sha256 do qid; nos casos-âncora devolve o esperado (para o gate de
    calibração passar); resposta de abstenção recebe 0 nas três notas de correção, para a
    âncora de abstenção ser exercitada sem inventar uma medição.
    """

    model_name = "dry-run-fake"
    version = "g6-dry"

    def __init__(
        self,
        calibracao: Sequence[Mapping[str, Any]] = (),
        *,
        abstencoes: Sequence[str] = (),
    ) -> None:
        self.calibracao = {str(caso.get("id")): dict(caso) for caso in calibracao}
        self.abstencoes = {str(qid) for qid in abstencoes}
        self.calls = 0
        self.prompts: list[tuple[str, str]] = []

    def _justificativa(self) -> str:
        return "fake: nota sintética do dry-run"

    def _corpo_calibracao(self, caso_id: str, rubrica_b: bool) -> str:
        caso = self.calibracao.get(caso_id) or {}
        esperado = dict(caso.get("esperado") or {})
        if rubrica_b:
            valores = dict(esperado.get("lastro") or {})
            nota = float(valores.get("faithfulness_nli", 1.0))
            return json.dumps(
                {
                    "faithfulness_nli": nota,
                    "contexto_suficiente": True,
                    "justificativas": {"faithfulness_nli": self._justificativa()},
                    "afirmacoes_sem_lastro": [],
                },
                ensure_ascii=False,
            )
        valores = dict(esperado.get("correcao") or {})
        notas = {campo: float(valores.get(campo, 1.0)) for campo in CAMPOS_CORRECAO}
        return json.dumps(
            {
                **notas,
                "justificativas": {campo: self._justificativa() for campo in CAMPOS_CORRECAO},
                "trecho_que_sustenta": "fake",
                "fatos_ausentes_ou_errados": [],
            },
            ensure_ascii=False,
        )

    def complete(self, system: str, user: str, *, timeout: float = 30) -> str:
        del timeout
        self.calls += 1
        self.prompts.append((system, user))
        caso = re.search(r"cal-\d{2}", user)
        rubrica_b = "RUBRICA B" in user
        if caso:
            return self._corpo_calibracao(caso.group(0), rubrica_b)
        achado = re.search(r"Item:\s*(\S+)", user)
        qid = achado.group(1) if achado else "sem-qid"
        nivel = int(hashlib.sha256(qid.encode("utf-8")).hexdigest()[:8], 16) % len(GRADE)
        nota = float(GRADE[nivel])
        abstencao = qid in self.abstencoes
        if abstencao:
            # A âncora de abstenção é exercitada, não inventada: quem não afirma nada
            # não pode receber nota de correção/lastro no dry-run.
            nota = 0.0
        if "RUBRICA UNIFICADA" in user:
            return json.dumps(
                {
                    "answer_correctness": nota,
                    "answer_relevance": nota,
                    "semantic_similarity": nota,
                    "faithfulness_nli": (None if abstencao else nota),
                    "contexto_suficiente": not abstencao,
                    "justificativas": {campo: self._justificativa() for campo in CAMPOS_CORRECAO}
                    | {"faithfulness_nli": self._justificativa()},
                    "trecho_que_sustenta": "fake",
                    "fatos_ausentes_ou_errados": [],
                },
                ensure_ascii=False,
            )
        if rubrica_b:
            return json.dumps(
                {
                    "faithfulness_nli": nota,
                    "contexto_suficiente": not abstencao,
                    "justificativas": {"faithfulness_nli": self._justificativa()},
                    "afirmacoes_sem_lastro": [],
                },
                ensure_ascii=False,
            )
        return json.dumps(
            {
                "answer_correctness": nota,
                "answer_relevance": nota,
                "semantic_similarity": nota,
                "justificativas": {campo: self._justificativa() for campo in CAMPOS_CORRECAO},
                "trecho_que_sustenta": "fake",
                "fatos_ausentes_ou_errados": [],
            },
            ensure_ascii=False,
        )


# --------------------------------------------------------------------------- evidência


def load_evidence_index(
    path: str | Path, *, protocolo: str
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Última linha 'ok' por (qid, rubrica, inputs_sha256), só do mesmo rubric/protocolo."""

    origem = Path(path)
    if not origem.is_file():
        return {}
    indice: dict[tuple[str, str, str], dict[str, Any]] = {}
    for linha in _read_raw(origem):
        if str(linha.get("status")) != "ok":
            continue
        if str(linha.get("rubric")) != RUBRIC_TAG:
            continue
        if str(linha.get("protocolo")) != protocolo:
            continue
        qid = str(linha.get("qid") or "")
        rubrica = str(linha.get("rubrica") or "")
        inputs = str(linha.get("inputs_sha256") or "")
        if not qid or rubrica not in _RUBRICA_CAMPOS or not inputs:
            continue
        indice[(qid, rubrica, inputs)] = linha
    return indice


def verdict_do_resume(
    item: JudgeItem,
    indice: Mapping[tuple[str, str, str], Mapping[str, Any]],
    engine: JudgeEngine,
) -> Verdict | None:
    """Reconstrói um Verdict só se todas as rubricas previstas têm evidência válida."""

    rubricas, motivos = engine.rubricas_do_item(item)
    scores: dict[str, float | None] = {campo: None for campo in CAMPOS}
    usadas: list[CallRecord] = []
    for rubrica in rubricas:
        chave = (
            item.qid,
            rubrica,
            inputs_sha256(item, rubrica=rubrica, protocolo=engine.cfg.protocolo),
        )
        linha = indice.get(chave)
        if linha is None:
            return None
        dados = dict(linha.get("scores") or {})
        for campo in _RUBRICA_CAMPOS[rubrica]:
            scores[campo] = dados.get(campo)
            if scores[campo] is None:
                motivos.setdefault(campo, "sem_afirmacao")
        usadas.append(
            CallRecord(
                qid=item.qid,
                rubrica=rubrica,
                pass_index=int(linha.get("pass_index") or 0),
                attempt=int(linha.get("attempt") or 1),
                prompt_sha256=str(linha.get("prompt_sha256") or ""),
                inputs_sha256=str(linha.get("inputs_sha256") or ""),
                status="ok",
                raw=str(linha.get("raw") or ""),
                scores={campo: dados.get(campo) for campo in _RUBRICA_CAMPOS[rubrica]},
                justificativas=dict(linha.get("justificativas") or {}),
                extras=dict(linha.get("extras") or {}),
                latency_ms=float(linha.get("latency_ms") or 0.0),
                ts=str(linha.get("ts") or ""),
            )
        )
    return Verdict(
        qid=item.qid,
        scores=scores,
        calls=usadas,
        status="julgado",
        motivo=None,
        motivos=motivos,
        pass_index=0,
        reaproveitado=True,
    )


# --------------------------------------------------------------------------- agregação


def _resultado_do_item(item: JudgeItem, verdict: Verdict) -> Resultado:
    return Resultado(
        qid=item.qid,
        categoria=item.categoria,
        dificuldade=item.dificuldade,
        desfecho=item.desfecho,
        abstencao=item.abstencao,
        claims=item.claims,
        scores=dict(verdict.scores),
        status=verdict.status,
        motivo=verdict.motivo,
        motivos=dict(verdict.motivos),
        gold_share=item.gold_share,
        groundedness=item.groundedness,
    )


def _resultado_do_registro(record: QuestionRecord, base: QuestionRecord) -> Resultado:
    judge = record.judge
    scores: dict[str, float | None] = {
        campo: (getattr(judge, campo) if judge is not None else None) for campo in CAMPOS
    }
    prov: dict[str, Any] = {}
    if record.trace is not None:
        extra = dict(record.trace.model_extra or {})
        if isinstance(extra.get("judge"), dict):
            prov = dict(extra["judge"])
    metricas = base.metricas
    tem_nota = any(valor is not None for valor in scores.values())
    return Resultado(
        qid=record.qid,
        categoria=base.categoria,
        dificuldade=base.dificuldade,
        desfecho=_desfecho(base),
        abstencao=bool(base.geracao.abstencao),
        claims=int(base.geracao.claims),
        scores=scores,
        status=str(prov.get("status") or ("julgado" if tem_nota else "falhou")),
        motivo=(str(prov["motivo"]) if prov.get("motivo") else None),
        motivos={},
        gold_share=(
            float(metricas.gold_citation_share)
            if metricas is not None and metricas.gold_citation_share is not None
            else None
        ),
        groundedness=(float(metricas.groundedness) if metricas is not None else None),
    )


def _por_grupo(
    resultados: Sequence[Resultado],
    atributo: str,
    *,
    min_n: int = MIN_N,
    campo: str = "answer_correctness",
) -> dict[str, dict[str, Any]]:
    grupos: dict[str, list[float | None]] = {}
    for resultado in resultados:
        chave = str(getattr(resultado, atributo) or "desconhecido")
        grupos.setdefault(chave, []).append(resultado.scores.get(campo))
    return {
        nome: aggregate(valores, min_n=min_n, rotulo=f"{atributo} {nome}")
        for nome, valores in sorted(grupos.items())
    }


def _cohen_kappa(pares: Sequence[tuple[bool, bool]]) -> float | None:
    n = len(pares)
    if n == 0:
        return None
    acordo = sum(1 for a, b in pares if a == b) / n
    p_a = sum(1 for a, _ in pares if a) / n
    p_b = sum(1 for _, b in pares if b) / n
    esperado = p_a * p_b + (1.0 - p_a) * (1.0 - p_b)
    if abs(1.0 - esperado) <= 1e-12:
        return None
    return round((acordo - esperado) / (1.0 - esperado), 6)


def _matriz_p6(resultados: Sequence[Resultado], *, min_n: int = MIN_N) -> dict[str, Any]:
    celulas = {
        "correcao_alta_e_cobertura_alta": 0,
        "correcao_alta_e_cobertura_baixa": 0,
        "correcao_baixa_e_cobertura_alta": 0,
        "correcao_baixa_e_cobertura_baixa": 0,
    }
    for resultado in resultados:
        correcao = resultado.scores.get("answer_correctness")
        cobertura = resultado.gold_share
        if correcao is None or cobertura is None:
            continue
        alta_correcao = correcao >= 0.75 - 1e-9
        alta_cobertura = cobertura >= 0.80 - 1e-9
        chave = (
            ("correcao_alta" if alta_correcao else "correcao_baixa")
            + "_e_"
            + ("cobertura_alta" if alta_cobertura else "cobertura_baixa")
        )
        celulas[chave] += 1
    detalhe = {
        chave: {"n": valor, "conclusivo": valor >= min_n} for chave, valor in celulas.items()
    }
    return {
        "eixos": {
            "correcao_alta": "answer_correctness >= 0,75",
            "cobertura_alta": "gold_citation_share >= 0,80",
        },
        "celulas": detalhe,
        "nota": (
            "Célula com n<10 não conclui; a cobertura deste run não decide P6/P3 sozinha "
            "(a regra exige cobertura >= 0,80 e o run mediu menos)."
        ),
    }


def _matriz_p7(resultados: Sequence[Resultado], *, min_n: int = MIN_N) -> dict[str, Any]:
    pares: list[tuple[bool, bool]] = []
    celulas = {"ambos_aprovam": 0, "so_verificador": 0, "so_juiz": 0, "nenhum": 0}
    for resultado in resultados:
        lastro = resultado.scores.get("faithfulness_nli")
        verificador = resultado.groundedness
        if lastro is None or verificador is None:
            continue
        veredito_verificador = abs(verificador - 1.0) <= 1e-9
        veredito_juiz = abs(lastro - 1.0) <= 1e-9
        pares.append((veredito_verificador, veredito_juiz))
        if veredito_verificador and veredito_juiz:
            celulas["ambos_aprovam"] += 1
        elif veredito_verificador:
            celulas["so_verificador"] += 1
        elif veredito_juiz:
            celulas["so_juiz"] += 1
        else:
            celulas["nenhum"] += 1
    return {
        "eixos": {
            "verificador_aprovou": "groundedness == 1,0",
            "juiz_aprovou": "faithfulness_nli == 1,0",
        },
        "celulas": {
            chave: {"n": valor, "conclusivo": valor >= min_n} for chave, valor in celulas.items()
        },
        "cohen_kappa": _cohen_kappa(pares),
        "n": len(pares),
        "nota": (
            "O verificador é degenerado neste run (1,0 nas respostas e 0,0 nas abstenções); "
            "o contraste não valida o juiz."
        ),
    }


def summarize(
    resultados: Sequence[Resultado],
    *,
    min_n: int = MIN_N,
) -> dict[str, Any]:
    com_resposta = [r for r in resultados if not r.abstencao]
    abstencao = [r for r in resultados if r.abstencao]
    com_afirmacao = [r for r in resultados if not r.abstencao and r.claims > 0]
    medido: dict[str, Any] = {}
    for campo in CAMPOS:
        bloco: dict[str, Any] = {
            "campo": campo,
            "todos": aggregate(
                [r.scores.get(campo) for r in resultados], min_n=min_n, rotulo=campo
            ),
            "com_resposta": aggregate(
                [r.scores.get(campo) for r in com_resposta],
                min_n=min_n,
                rotulo=f"{campo} com_resposta",
            ),
            "abstencao": aggregate(
                [r.scores.get(campo) for r in abstencao],
                min_n=min_n,
                rotulo=f"{campo} abstencao",
            ),
        }
        if campo == "faithfulness_nli":
            bloco["com_afirmacao"] = aggregate(
                [r.scores.get(campo) for r in com_afirmacao],
                min_n=min_n,
                rotulo=f"{campo} com_afirmacao",
            )
        medido[campo] = bloco
    n_respondiveis = len(resultados)
    n_abstencoes = len(abstencao)
    teto = (n_respondiveis - n_abstencoes) / n_respondiveis if n_respondiveis else None
    medido["answer_correctness"]["teto_aritmetico"] = teto
    medido["answer_correctness"]["teto_base"] = {
        "respondiveis": n_respondiveis,
        "abstencoes": n_abstencoes,
        "com_resposta": len(com_resposta),
    }
    suspeitas = [
        {
            "qid": r.qid,
            "answer_correctness": r.scores.get("answer_correctness"),
        }
        for r in resultados
        if r.abstencao and float(r.scores.get("answer_correctness") or 0.0) > 0.25
    ]
    desfechos: Counter[str] = Counter(r.desfecho for r in resultados)
    return {
        "medido": medido,
        "agregados": {
            "por_categoria": _por_grupo(resultados, "categoria", min_n=min_n),
            "por_dificuldade": _por_grupo(resultados, "dificuldade", min_n=min_n),
            "por_desfecho": _por_grupo(resultados, "desfecho", min_n=min_n),
        },
        "matrizes": {
            "P6_P3": _matriz_p6(resultados, min_n=min_n),
            "P7": _matriz_p7(resultados, min_n=min_n),
        },
        "suspeitas_leniencia": suspeitas,
        "taxa_suspeitas": (len(suspeitas) / n_abstencoes if n_abstencoes else 0.0),
        "coorte": {
            "respondiveis": n_respondiveis,
            "com_resposta": len(com_resposta),
            "abstencao": n_abstencoes,
            "com_afirmacao": len(com_afirmacao),
            "desfechos": dict(sorted(desfechos.items())),
        },
    }


def compute_agreement(
    amostra: Sequence[str],
    pass_a: Mapping[str, Verdict],
    pass_b: Mapping[str, Verdict],
) -> dict[str, Any]:
    campos: dict[str, Any] = {}
    for campo in CAMPOS:
        pares: list[tuple[str, float | None, float | None]] = []
        for qid in amostra:
            if qid not in pass_a or qid not in pass_b:
                continue
            pares.append(
                (
                    qid,
                    pass_a[qid].scores.get(campo),
                    pass_b[qid].scores.get(campo),
                )
            )
        campos[campo] = agreement(pares)
    return {"n": len(amostra), "qids": list(amostra), "campos": campos}


def sample_qids(items: Sequence[JudgeItem], tamanho: int, *, seed: int = SAMPLE_SEED) -> list[str]:
    if tamanho <= 0 or not items:
        return []
    qids = sorted(item.qid for item in items)
    k = min(tamanho, len(qids))
    return sorted(random.Random(seed).sample(qids, k))


# --------------------------------------------------------------------------- não medido


NAO_MEDIDO: tuple[dict[str, str], ...] = (
    {
        "campo": "faithfulness_nli (juiz)",
        "efeito": (
            "N1: não é NLI; é a opinião do juiz sobre o contexto entregue, sem entailment "
            "model nem rótulo por claim"
        ),
        "como_medir": "NLI multilíngue (ex. DeBERTa-MNLI) ou API de entailment, por claim",
    },
    {
        "campo": "semantic_similarity (juiz)",
        "efeito": "N2: não é cosseno; não há encoder offline nesta máquina",
        "como_medir": "OpenRouterEncoder (rede) ou sentence-transformers (extra ml)",
    },
    {
        "campo": "independência do juiz",
        "efeito": "N3: o mesmo modelo gratuito do gerador julga; auto-preferência não medida",
        "como_medir": "--model de outra família + kappa entre juízes",
    },
    {
        "campo": "avaliação cega",
        "efeito": "N4: o juiz vê a resposta_esperada (é o pedido do item); ancoragem não medida",
        "como_medir": "juiz cego por rubrica sem referência + anotação humana",
    },
    {
        "campo": "acurácia do juiz contra humano",
        "efeito": "N5: os 4 casos-âncora são calibração interna, não validação humana",
        "como_medir": "30 respostas anotadas por duas pessoas e kappa humano x juiz",
    },
    {
        "campo": "o direito objetivo",
        "efeito": "N6: a referência é uma redação (campo fonte da pergunta), não o direito",
        "como_medir": "revisão jurídica por especialista",
    },
    {
        "campo": "produção",
        "efeito": "N8: julga o replay de 09/11, 40 perguntas, um modelo gratuito",
        "como_medir": "canário com o mesmo schema em tráfego real",
    },
    {
        "campo": "custo em USD",
        "efeito": "N9: o modelo free não devolve preço; só chamadas lógicas e latência",
        "como_medir": "contabilidade do provedor",
    },
    {
        "campo": "deriva do modelo free",
        "efeito": "N10: a medição é de uma janela",
        "como_medir": "repetir a amostra em outra semana e comparar kappa",
    },
)


def _nao_medido(cfg: JudgeConfig, *, modelo_observado: bool = True) -> list[dict[str, str]]:
    entradas = [dict(item) for item in NAO_MEDIDO]
    if not modelo_observado:
        entradas.insert(
            0,
            {
                "campo": "modelo servido pelo provedor (auto-roteador)",
                "efeito": (
                    "(modelo servido não exposto) nenhuma resposta trouxe o campo model "
                    "nesta rodada (dry-run ou cliente injetado)"
                ),
                "como_medir": (
                    "rodada real: o campo model de cada resposta HTTP é gravado em "
                    "modelo_servido na evidência e em juiz.modelo_servido no meta"
                ),
            },
        )
    if cfg.dry_run:
        for campo in CAMPOS:
            entradas.insert(
                0,
                {
                    "campo": f"{campo} (fake do dry-run)",
                    "efeito": "o dry-run prova o código, não o modelo: as notas são sintéticas",
                    "como_medir": "rodada real (--model) com a evidência por chamada",
                },
            )
    return entradas


# --------------------------------------------------------------------------- relatório


def _modelos_texto(juiz: Mapping[str, Any]) -> str:
    bloco = juiz.get("modelo_servido") or {}
    valores = bloco.get("valores") or {}
    if not valores:
        return "—"
    return ", ".join(f"{modelo} ({quantidade})" for modelo, quantidade in valores.items())


def _num(valor: Any, casas: int = 3) -> str:
    if valor is None:
        return "—"
    return f"{float(valor):.{casas}f}".replace(".", ",")


def _ic(intervalo: Any) -> str:
    if not intervalo:
        return "—"
    return f"[{_num(intervalo[0])}; {_num(intervalo[1])}]"


def _proporcao(bloco: Any) -> str:
    if not isinstance(bloco, dict):
        return "—"
    return f"{bloco['k']}/{bloco['de']} = {_num(bloco['valor'])}"


def _histograma_texto(histograma: Any) -> str:
    if not isinstance(histograma, dict) or not histograma:
        return "—"
    return " ".join(f"{chave}:{valor}" for chave, valor in histograma.items())


def _linha_campo(campo: str, bloco: Mapping[str, Any]) -> str:
    if bloco.get("suprimida"):
        return f"| {campo} | {bloco['n']} | suprimida (n<{MIN_N}) | — | — | — | — |"
    return (
        f"| {campo} | {bloco['n']} | {_num(bloco['media'])} | {_num(bloco['erro_padrao'])} | "
        f"{_proporcao(bloco['p_completa'])} | {_proporcao(bloco['p_aceitavel'])} | "
        f"{_ic(bloco['p_completa']['ic95'])} | {_histograma_texto(bloco['histograma'])} |"
    )


def _tabela_grupos(titulo: str, grupos: Mapping[str, Mapping[str, Any]]) -> list[str]:
    linhas = [f"**{titulo}**", "", "| grupo | n | média | leitura |", "| --- | --- | --- | --- |"]
    for nome, bloco in grupos.items():
        if bloco.get("suprimida"):
            linhas.append(f"| {nome} | {bloco['n']} | — | {bloco.get('motivo')} |")
        else:
            linhas.append(
                f"| {nome} | {bloco['n']} | {_num(bloco['media'])} | "
                f"p(>=0,75) = {_proporcao(bloco['p_aceitavel'])} |"
            )
    linhas.append("")
    return linhas


def _grupos_suprimidos(meta: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    suprimidos: list[tuple[str, Mapping[str, Any]]] = []
    for campo, bloco in meta["medido"].items():
        for sub, valor in bloco.items():
            if isinstance(valor, dict) and valor.get("suprimida"):
                suprimidos.append((f"{campo} / {sub}", valor))
    for grupo, valores in meta["agregados"].items():
        for nome, bloco in valores.items():
            if bloco.get("suprimida"):
                suprimidos.append((f"{grupo.removeprefix('por_')} {nome}", bloco))
    return suprimidos


def render_report(meta: Mapping[str, Any]) -> str:
    """Relatório markdown de 9 seções fixas (§6.10) + as 7 ressalvas (§3.1)."""

    juiz = meta["juiz"]
    julgamento = meta["julgamento"]
    integridade = meta["integridade"]
    medido = meta["medido"]
    linhas: list[str] = []
    linhas.append(f"# Juiz G6 — correção, relevância, lastro e similaridade ({meta['run_id']})")
    linhas.append("")
    if juiz.get("dry_run"):
        linhas.append(
            "> **DRY-RUN**: nenhuma chamada ao provedor. As notas são sintéticas (juiz offline "
            "determinístico): este relatório prova o código, não o modelo."
        )
        linhas.append("")
    if not juiz["calibracao"].get("ok"):
        linhas.append(
            "> **juiz nao calibrado**: a calibração de 4 casos-âncora reprovou; os números abaixo "
            "não valem como medida de acurácia (ver §5)."
        )
        linhas.append("")
    if julgamento.get("parcial"):
        linhas.append(
            "> **julgamento parcial**: disjuntor/orçamento interromperam a rodada; as perguntas "
            "afetadas estão em julgamento.motivos."
        )
        linhas.append("")
    if julgamento.get("taxa_suspeitas", 0.0) > 0.20:
        linhas.append(
            "> **o juiz não aplicou a âncora de abstenção**: correção acima de 0,25 em abstenções "
            f"em {_num(julgamento.get('taxa_suspeitas'), 3)} dos casos (limite 0,20)."
        )
        linhas.append("")

    linhas += [
        "## 1. Cabeçalho",
        "",
        "| item | valor |",
        "| --- | --- |",
        f"| run_id | {meta['run_id']} |",
        f"| gerado_em | {meta['gerado_em']} |",
        f"| modelo do juiz | {juiz['model']} |",
        f"| rubrica | {juiz['rubric']} |",
        f"| protocolo | {juiz['protocolo']} |",
        f"| as_of | {juiz['as_of']} |",
        f"| mesmo modelo do gerador | {juiz['mesmo_modelo_do_gerador']} |",
        f"| chamadas lógicas | {meta['rede']['chamadas_logicas']} |",
        f"| chamadas HTTP (piso) | {meta['rede']['chamadas_http']} |",
        f"| linhas lidas / escritas | {integridade['linhas_lidas']} / "
        f"{integridade['linhas_escritas']} |",
        f"| sha256 do sidecar (antes) | {integridade['original_sha256_antes']} |",
        f"| sha256 do sidecar (depois) | {integridade['original_sha256_depois']} |",
        f"| original intacto | {integridade['original_intacto']} |",
        *(
            [f"| modelo servido (observado) | {_modelos_texto(juiz)} |"]
            if (juiz.get("modelo_servido") or {}).get("observado")
            else []
        ),
        "",
        f"Comando: {meta['comando']}",
        "",
        "## 2. Números medidos",
        "",
    ]

    base = medido["answer_correctness"].get("teto_base") or {}
    teto = medido["answer_correctness"].get("teto_aritmetico")
    if teto is not None and base:
        linhas.append(
            f"**Teto aritmético da correção: {base.get('com_resposta')}/"
            f"{base.get('respondiveis')} = {_num(teto)}.** "
            f"{base.get('abstencoes')} das {base.get('respondiveis')} respostas não afirmam nada "
            "(abstenção/recusa) e recebem 0 por convenção; o agregado de answer_correctness não "
            "pode passar desse teto. O número comparável entre braços é o de com_resposta, não "
            "o agregado."
        )
        linhas.append("")
    linhas += [
        "Média de nota não é proporção e não tem IC de Wilson: para a média o relatório mostra "
        "média e erro-padrão; o IC95 abaixo é o da proporção p(1,0).",
        "",
        "| campo | n | média | erro-padrão | p(1,0) | p(>=0,75) | IC95 | histograma |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for campo in CAMPOS:
        linhas.append(_linha_campo(campo, medido[campo]["todos"]))
    linhas += [
        "",
        "| corte | n | média | p(>=0,75) | IC95 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for sub in ("com_resposta", "abstencao"):
        bloco = medido["answer_correctness"][sub]
        if bloco.get("suprimida"):
            linhas.append(f"| {sub} | {bloco['n']} | {bloco.get('motivo')} | — | — |")
        else:
            linhas.append(
                f"| {sub} | {bloco['n']} | {_num(bloco['media'])} | "
                f"{_proporcao(bloco['p_aceitavel'])} | {_ic(bloco['p_aceitavel']['ic95'])} |"
            )
    linhas.append("")

    linhas += ["## 3. Por desfecho, categoria e dificuldade", ""]
    linhas += _tabela_grupos("Por desfecho", meta["agregados"]["por_desfecho"])
    linhas += _tabela_grupos("Por categoria", meta["agregados"]["por_categoria"])
    linhas += _tabela_grupos("Por dificuldade", meta["agregados"]["por_dificuldade"])

    linhas += [
        "## 3.1 Grupos suprimidos (n<10)",
        "",
        "A supressão por (grupo, campo) precede toda leitura: abaixo do piso o grupo aparece "
        "com n e **sem média**.",
        "",
        "| grupo | n | motivo |",
        "| --- | --- | --- |",
    ]
    suprimidos = _grupos_suprimidos(meta)
    if suprimidos:
        for nome, bloco in suprimidos:
            linhas.append(f"| {nome} | {bloco['n']} | {bloco.get('motivo')} |")
    else:
        linhas.append("| (nenhum) | 0 | nenhum grupo abaixo do piso |")
    linhas.append("")

    linhas += ["## 4. Concordância (piso de ruído)", ""]
    concordancia = meta.get("concordancia") or {}
    if not concordancia.get("qids"):
        linhas += [
            "Não medida nesta rodada (--repeat-sample 0): sem segunda passagem não há piso de "
            "ruído e nenhuma comparação entre grupos deve ser lida como estável.",
            "",
        ]
    else:
        linhas += [
            f"Amostra de {concordancia['n']} qids (semente {concordancia['seed']}): "
            + ", ".join(concordancia["qids"]),
            "",
            "| campo | n | % acordo | MAD | κ (kappa quadrática) | maior salto | leitura |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for campo, bloco in concordancia["campos"].items():
            kappa = bloco.get("kappa_quadratica")
            linhas.append(
                f"| {campo} | {bloco['n']} | {_num(bloco['pct_acordo'])} | "
                f"{_num(bloco['mad'])} | "
                f"{_num(kappa) if kappa is not None else 'indefinida (variancia_zero)'} | "
                f"{_num(bloco['maior_salto'])} | {bloco['leitura']} |"
            )
        linhas.append("")
        if concordancia.get("ordem"):
            linhas.append("Sonda de ordem (--repeat-swap):")
            linhas.append("")
            for campo, bloco in concordancia["ordem"].items():
                linhas.append(
                    f"- {campo}: κ = {_num(bloco['kappa_quadratica'])}, "
                    f"acordo = {_num(bloco['pct_acordo'])}, leitura = {bloco['leitura']}"
                )
            linhas.append("")

    linhas += ["## 5. Calibração (4 casos-âncora)", ""]
    painel = juiz["calibracao"]
    linhas += [
        f"ok = {painel.get('ok')} (chamadas: {painel.get('n_chamadas')}); os extremos têm "
        "tolerância zero de propósito: é o que separa leniência de ruído.",
        "",
        "| caso | rubrica | campo | esperado | obtido | tolerância | ok |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for caso in painel.get("casos", []):
        linhas.append(
            f"| {caso['caso']} | {caso['rubrica']} | {caso['campo']} | {_num(caso['esperado'], 2)} "
            f"| {_num(caso['obtido'], 2)} | {_num(caso['tolerancia'], 2)} | {caso['ok']} |"
        )
    linhas.append("")

    p6 = meta["matrizes"]["P6_P3"]
    p7 = meta["matrizes"]["P7"]
    linhas += [
        "## 6. Matrizes P6/P3 e P7",
        "",
        f"P6/P3 — correção alta ({p6['eixos']['correcao_alta']}) x cobertura alta "
        f"({p6['eixos']['cobertura_alta']}):",
        "",
        "| célula | n | conclusivo |",
        "| --- | --- | --- |",
    ]
    for celula, bloco in p6["celulas"].items():
        linhas.append(f"| {celula} | {bloco['n']} | {bloco['conclusivo']} |")
    linhas += ["", p6["nota"], ""]
    linhas += [
        f"P7 — verificador ({p7['eixos']['verificador_aprovou']}) x juiz "
        f"({p7['eixos']['juiz_aprovou']}): n = {p7['n']}, Cohen κ = "
        f"{_num(p7['cohen_kappa']) if p7['cohen_kappa'] is not None else 'indefinida'}.",
        "",
        "| célula | n | conclusivo |",
        "| --- | --- | --- |",
    ]
    for celula, bloco in p7["celulas"].items():
        linhas.append(f"| {celula} | {bloco['n']} | {bloco['conclusivo']} |")
    linhas += ["", p7["nota"], ""]

    linhas += [
        "## 7. O que não foi medido",
        "",
        "| campo | efeito | como medir |",
        "| --- | --- | --- |",
    ]
    for entrada in meta["nao_medido"]:
        linhas.append(f"| {entrada['campo']} | {entrada['efeito']} | {entrada['como_medir']} |")
    linhas.append("")

    linhas += [
        "## 8. Reprodução",
        "",
        "| arquivo | conteúdo |",
        "| --- | --- |",
        f"| {meta['arquivos']['julgado']} | registros v1 com judge e trace.judge; o original "
        "nunca é escrito |",
        f"| {meta['arquivos']['evidencia']} | 1 linha por chamada lógica, append-only, raw "
        "truncado em 4000 caracteres |",
        f"| {meta['arquivos']['meta']} | configuração, coorte, calibração, P13, agregados, "
        "concordância, integridade |",
        f"| {meta['arquivos']['calibracao']} | painel de calibração |",
        "",
        "Comando exato da rodada:",
        "",
        f"    {meta['comando']}",
        "",
        "## 9. Ressalvas (as sete obrigatórias)",
        "",
        "1. **Juiz não é NLI nem cosseno**: faithfulness_nli e semantic_similarity são opinião "
        "de um LLM; não são entailment nem similaridade por embedding (cosseno) e não são "
        "comparáveis a limiares de NLI/embedding da literatura.",
        "2. **Mesmo modelo do gerador**: o modelo do juiz é o mesmo que gerou as respostas "
        f"({juiz['model']}); auto-preferência não medida. O meta grava "
        "juiz.mesmo_modelo_do_gerador e --model é o caminho de saída.",
        "3. **Temperatura 0 é pedida, não garantida**: o corpo da requisição leva temperature 0, "
        "mas o provedor gratuito pode ignorar; a concordância medida é o que quantifica o ruído.",
        "4. **O juiz vê a resposta_esperada**: não é avaliação cega, e a resposta_esperada é uma "
        "redação de referência (campo fonte da pergunta), não o direito objetivo.",
        "5. **Abstenção conta 0**: 5 das 35 respostas não afirmam nada, o que fixa o teto "
        "aritmético da média em 30/35 = 0,857; o número comparável entre braços é o das "
        "respostas com_resposta.",
        "6. **n<10 é suprimido**: por categoria só medida_protetiva sustenta leitura neste "
        "corte; os demais grupos aparecem com n e sem média na seção de suprimidos.",
        "7. **É o replay de 09/11, não produção**: 40 perguntas, uma recuperação congelada e "
        "um modelo gratuito; nada aqui generaliza para tráfego real.",
        "",
    ]
    return "\n".join(linhas)


# --------------------------------------------------------------------------- persistência


def apply_judge(
    payload: Mapping[str, Any],
    verdict: Verdict | None,
    *,
    prov: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Mutação cirúrgica: só "judge" e "trace.judge" mudam (§6.9).

    O round-trip por read_records/to_json_line descarta chave desconhecida em payload,
    metricas e geracao, então o arquivo julgado é montado a partir do dict JSON original.
    """

    novo = dict(payload)
    notas = {
        campo: (verdict.scores.get(campo) if verdict is not None else None) for campo in CAMPOS
    }
    novo["judge"] = notas if any(valor is not None for valor in notas.values()) else None
    trace = novo.get("trace")
    if prov is not None:
        if isinstance(trace, dict):
            novo["trace"] = {**trace, "judge": dict(prov)}
        elif trace is None:
            novo["trace"] = {"judge": dict(prov)}
    return novo


def _provenance(verdict: Verdict, cfg: JudgeConfig) -> dict[str, Any]:
    return {
        "rubric": RUBRIC_TAG,
        "model": cfg.model,
        "pass": verdict.pass_index,
        "calls": len(verdict.calls),
        "status": verdict.status,
        "motivo": verdict.motivo,
        "reaproveitado": verdict.reaproveitado,
        "dry_run": cfg.dry_run,
        "ts": _now_iso(),
    }


def _artefatos_reais(run_id: str, runs_dir: Path) -> dict[Path, str]:
    """Os cinco artefatos de uma rodada REAL; o dry-run nunca escreve neles (§16)."""

    return {
        runs_dir / f"{run_id}.judged.jsonl": "--out",
        runs_dir / f"{run_id}.judge-calls.jsonl": "--evidence",
        runs_dir / f"{run_id}.judge.meta.json": "--meta-out",
        runs_dir / f"{run_id}.judge.calibracao.json": "painel de calibração",
        runs_dir / f"{run_id}.judge.md": "--report",
    }


def _meta_de_rodada_real(path: Path) -> bool:
    """True só quando o JSON existe e se declara explicitamente de uma rodada real."""

    if not path.is_file():
        return False
    try:
        dados = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(dados, dict):
        return False
    juiz = dados.get("juiz")
    if isinstance(juiz, dict) and juiz.get("dry_run") is False:
        return True
    return dados.get("dry_run") is False


def _proteger_artefatos_reais(
    out: Path,
    evidence: Path,
    meta_out: Path,
    report: Path,
    reais: Mapping[Path, str],
) -> None:
    """O dry-run escreve só em <run>.dryrun.*; nunca sobrescreve artefato real."""

    for rotulo, caminho in (
        ("--out", out),
        ("--evidence", evidence),
        ("--meta-out", meta_out),
        ("--report", report),
    ):
        if caminho in reais:
            raise SetupError(
                f"--dry-run não pode escrever {rotulo} com o nome de uma rodada real "
                f"({caminho.name}): todo artefato de dry-run leva .dryrun. no nome"
            )
    if _meta_de_rodada_real(meta_out):
        raise SetupError(
            f"--dry-run não pode sobrescrever o meta de uma rodada real ({meta_out}): "
            "o arquivo já existe com dry_run=false"
        )


def _write_json(path: str | Path, payload: Mapping[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_json_line(payload) + "\n", encoding="utf-8")


def _comando(argv: Sequence[Any]) -> str:
    partes: list[str] = []
    for item in argv:
        texto = str(item)
        partes.append(f'"{texto}"' if " " in texto else texto)
    return "python scripts/judge_run.py " + " ".join(partes)


def _progress_printer(indice: int, total: int, item: JudgeItem, verdict: Verdict) -> None:
    print(
        f"[{indice}/{total}] {item.qid} {verdict.status} ({len(verdict.calls)} chamada(s))",
        file=sys.stderr,
    )


def _painel_vazio(*, executada: bool = False) -> dict[str, Any]:
    return {
        "ok": None,
        "executada": executada,
        "casos": [],
        "falhas": [],
        "n_chamadas": 0,
        "rubric": RUBRIC_TAG,
        "model": None,
        "gerado_em": _now_iso(),
    }


def _julgado_de_dry_run(julgados: Sequence[QuestionRecord]) -> bool:
    """True quando alguma linha julgada declara trace.judge.dry_run=true (v3+)."""

    for record in julgados:
        if record.trace is None:
            continue
        extra = dict(record.trace.model_extra or {})
        prov = extra.get("judge")
        if isinstance(prov, dict) and prov.get("dry_run") is True:
            return True
    return False


def _foi_julgado(record: QuestionRecord) -> bool:
    if record.judge is not None:
        return True
    if record.trace is None:
        return False
    extra = dict(record.trace.model_extra or {})
    return isinstance(extra.get("judge"), dict)


# --------------------------------------------------------------------------- CLI


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="judge_run.py",
        description=(
            "Juiz LLM de correção, relevância, lastro e similaridade contra a "
            "resposta_esperada (item G6). O sidecar original nunca é escrito."
        ),
    )
    parser.add_argument("--sidecar", required=True, help="registros v1 a julgar")
    parser.add_argument("--questions", default=str(DEFAULT_QUESTIONS))
    parser.add_argument("--calibration-file", default=str(DEFAULT_CALIBRATION))
    parser.add_argument("--out", default=None)
    parser.add_argument("--evidence", default=None)
    parser.add_argument("--meta-out", default=None)
    parser.add_argument("--report", default=None)
    parser.add_argument("--runs-dir", default=str(DEFAULT_RUNS_DIR))
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--qids", default=None)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--min-interval", type=float, default=None)
    parser.add_argument("--max-calls", type=int, default=0)
    parser.add_argument("--max-attempts", type=int, default=2)
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--max-tokens", type=int, default=700)
    parser.add_argument("--retry-sleep", type=float, default=5.0)
    parser.add_argument("--max-falhas-consecutivas", type=int, default=6)
    parser.add_argument("--min-n", type=int, default=MIN_N)
    parser.add_argument("--repeat-sample", type=int, default=10)
    parser.add_argument("--repeat-swap", action="store_true")
    parser.add_argument("--single-call", action="store_true")
    parser.add_argument(
        "--calibration",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="liga/desliga o gate de calibração (default: ligado)",
    )
    parser.add_argument("--require-calibration", action="store_true")
    parser.add_argument(
        "--zdr", action=argparse.BooleanOptionalAction, default=None, help="zero data retention"
    )
    parser.add_argument("--data-collection", choices=("deny", "allow"), default="deny")
    parser.add_argument("--max-context-tokens", type=int, default=2000)
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--corpus", default=str(DEFAULT_CORPUS))
    parser.add_argument("--seed", default=str(DEFAULT_SEED))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--report-only", action="store_true")
    parser.add_argument("--progress", action=argparse.BooleanOptionalAction, default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)
    args.argv = list(argv) if argv is not None else list(sys.argv[1:])
    return args


def _cfg_from_args(args: argparse.Namespace, as_of: date | None) -> JudgeConfig:
    min_interval = args.min_interval
    if min_interval is None:
        min_interval = FREE_MIN_INTERVAL if "free" in str(args.model).lower() else 0.0
    progress = (not args.dry_run) if args.progress is None else bool(args.progress)
    return JudgeConfig(
        model=str(args.model),
        min_interval=float(min_interval),
        max_attempts=max(1, int(args.max_attempts)),
        max_calls=max(0, int(args.max_calls)),
        timeout=float(args.timeout),
        max_tokens=max(0, int(args.max_tokens)),
        retry_sleep=max(0.0, float(args.retry_sleep)),
        max_falhas_consecutivas=max(1, int(args.max_falhas_consecutivas)),
        min_n=max(1, int(args.min_n)),
        repeat_sample=max(0, int(args.repeat_sample)),
        repeat_swap=bool(args.repeat_swap),
        single_call=bool(args.single_call),
        zdr=(True if args.zdr is None else bool(args.zdr)),
        data_collection=cast(Literal["deny", "allow"], str(args.data_collection)),
        max_context_tokens=max(0, int(args.max_context_tokens)),
        as_of=as_of,
        dry_run=bool(args.dry_run),
        calibration=(True if args.calibration is None else bool(args.calibration)),
        require_calibration=bool(args.require_calibration),
        progress=progress,
    )


def _run(args: argparse.Namespace, *, judge_factory: Callable[..., Any] | None = None) -> int:
    inicio = time.monotonic()
    sidecar = Path(args.sidecar).expanduser().resolve()
    if not sidecar.is_file():
        raise SetupError(f"--sidecar não encontrado: {sidecar}")
    sha_antes = _sha_file(sidecar)
    bruto = _read_raw(sidecar)
    try:
        records = read_records(sidecar)
    except Exception as exc:
        raise SetupError(f"--sidecar inválido: {exc}") from exc
    if len(bruto) != len(records):
        raise SetupError("--sidecar: linhas decodificadas e validadas divergem")

    run_ids = sorted({record.run_id for record in records})
    if len(run_ids) > 1:
        raise SetupError(f"--sidecar: run_id divergente entre linhas: {run_ids}")
    run_do_arquivo = run_ids[0] if run_ids else None
    if args.run_id and run_do_arquivo and args.run_id != run_do_arquivo:
        raise SetupError(
            f"--run-id {args.run_id!r} diverge do run_id do arquivo ({run_do_arquivo!r})"
        )
    run_id = str(args.run_id or run_do_arquivo or "run-sem-id")

    perguntas_path = Path(args.questions).expanduser().resolve()
    if not perguntas_path.is_file():
        raise SetupError(f"--questions não encontrado: {perguntas_path}")
    try:
        perguntas = {questao.id: questao for questao in load_questions(perguntas_path)}
    except Exception as exc:
        raise SetupError(f"--questions inválido: {exc}") from exc
    sem_referencia = sorted({record.qid for record in records if record.qid not in perguntas})
    if sem_referencia:
        raise SetupError(
            "--questions: sem resposta_esperada para "
            + ", ".join(sem_referencia[:5])
            + ("..." if len(sem_referencia) > 5 else "")
        )

    as_of: date | None = None
    if args.as_of:
        try:
            as_of = date.fromisoformat(str(args.as_of))
        except ValueError as exc:
            raise SetupError(f"--as-of inválido: {args.as_of!r}") from exc
    else:
        as_of = _as_of_do_meta(sidecar)
    if as_of is None:
        raise SetupError(
            "--as-of não informado e o meta do run não tem recuperacao.as_of: a versão do "
            "dispositivo mudaria o texto e o lastro (nunca usar a data de hoje em silêncio)"
        )

    dry = bool(args.dry_run)
    runs_dir = Path(args.runs_dir).expanduser().resolve()
    sufixo = ".dryrun" if dry else ""
    reais = _artefatos_reais(run_id, runs_dir)
    out = (
        Path(args.out).expanduser().resolve()
        if args.out
        else runs_dir / f"{run_id}{sufixo}.judged.jsonl"
    )
    evidence = (
        Path(args.evidence).expanduser().resolve()
        if args.evidence
        else runs_dir / f"{run_id}{sufixo}.judge-calls.jsonl"
    )
    meta_out = (
        Path(args.meta_out).expanduser().resolve()
        if args.meta_out
        else runs_dir / f"{run_id}{sufixo}.judge.meta.json"
    )
    report = (
        Path(args.report).expanduser().resolve()
        if args.report
        else runs_dir / f"{run_id}{sufixo}.judge.md"
    )
    ablation = runs_dir / f"{run_id}{sufixo}.judge.calibracao.json"
    if out == sidecar:
        raise SetupError(
            "--out não pode ser o próprio sidecar: o arquivo julgado é sempre um arquivo novo"
        )
    for rotulo, caminho in (
        ("--evidence", evidence),
        ("--meta-out", meta_out),
        ("--report", report),
    ):
        if caminho == sidecar:
            raise SetupError(f"{rotulo} não pode apontar para o sidecar original")
    if dry:
        _proteger_artefatos_reais(out, evidence, meta_out, report, reais)
    if dry and "docs" in report.parts:
        raise SetupError(
            "--dry-run não pode gerar relatório versionado em docs/: use --report em data/eval/runs"
        )
    if args.report_only and not out.is_file():
        raise SetupError(f"--report-only exige o arquivo julgado existente: {out}")
    reparseadas = 0

    cfg = _cfg_from_args(args, as_of)
    qids = [pedaco.strip() for pedaco in str(args.qids or "").split(",") if pedaco.strip()]
    repo = None if args.report_only else load_repo(args.corpus, args.seed)
    items, ignoradas = load_items(
        records,
        perguntas,
        limit=int(args.limit or 0),
        qids=qids or None,
        as_of=as_of,
        repo=repo,
        max_context_tokens=cfg.max_context_tokens,
    )
    previsto = 5 + 2 * len(items) + 2 * cfg.repeat_sample + 11
    if cfg.max_calls <= 0:
        cfg = replace(cfg, max_calls=previsto)

    anterior: dict[str, Any] = {}
    if args.report_only and meta_out.is_file():
        try:
            anterior = json.loads(meta_out.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            anterior = {}
    juiz_anterior = dict(anterior.get("juiz") or {})

    verdicts: dict[str, Verdict] = {}
    reaproveitadas = 0
    concordancia: dict[str, Any] = {
        "n": 0,
        "seed": SAMPLE_SEED,
        "qids": [],
        "campos": {},
        "ordem": None,
    }
    painel_calibracao = _painel_vazio(executada=cfg.calibration)
    p13_block: dict[str, Any] = {
        "eventos": 0,
        "perguntas": 0,
        "perguntas_na_coorte": len(items),
        "taxa_por_pergunta": None,
        "taxa_por_chamada": None,
        "por_tipo": {},
        "chamadas_evidenciadas": 0,
    }
    chamadas_juiz = 0
    chamadas_calibracao = 0
    preflight_calls = 0
    tracker: ModeloTracker | None = None
    cliente_http: RecordingHTTPClient | None = None
    modelo_preflight: str | None = None
    erros_transporte = 0
    estado_final: dict[str, Any] = {
        "circuito_aberto": False,
        "orcamento_esgotado": False,
    }

    if args.report_only:
        try:
            julgados = read_records(out)
        except Exception as exc:
            raise SetupError(f"--report-only: arquivo julgado inválido: {exc}") from exc
        origem = {record.qid: record for record in records}
        resultados = [
            _resultado_do_registro(record, origem[record.qid])
            for record in julgados
            if record.qid in origem and _foi_julgado(record)
        ]
        if _julgado_de_dry_run(julgados):
            # Mesma regra do §16: dado de dry-run não vira artefato com nome de rodada real.
            if args.meta_out is None or args.report is None:
                raise SetupError(
                    "--report-only sobre um julgado de dry-run não escreve artefato com nome de "
                    "rodada real: passe --meta-out e --report com .dryrun. no nome"
                )
            cfg = replace(cfg, dry_run=True)
        reaproveitadas = int((anterior.get("julgamento") or {}).get("reaproveitadas") or 0)
        painel_calibracao = dict(juiz_anterior.get("calibracao") or painel_calibracao)
        p13_block = dict(juiz_anterior.get("p13") or p13_block)
        concordancia = dict(anterior.get("concordancia") or concordancia)
        linhas_escritas = 0
    else:
        if cfg.dry_run:
            casos_dry = load_calibration(args.calibration_file) if cfg.calibration else []
            client: Any = DryRunJudge(
                casos_dry,
                abstencoes=[item.qid for item in items if not item.tem_afirmacao],
            )
        elif judge_factory is not None:
            client = judge_factory(cfg)
        else:
            try:
                settings = Settings()
            except Exception as exc:
                raise SetupError(f"configuração do provedor inválida: {exc}") from exc
            if not str(getattr(settings, "openrouter_api_key", "") or "").strip():
                raise SetupError("OPENROUTER_API_KEY ausente: configure a chave ou use --dry-run")
            tracker = ModeloTracker()
            cliente_http = RecordingHTTPClient(httpx.Client(), tracker)
            client = build_client(cfg, settings=settings, http_client=cliente_http)
            cursor_preflight = tracker.cursor()
            preflight(client, cfg)
            preflight_calls = 1
            modelo_preflight = tracker.desde(cursor_preflight)

        def _emit_evidence(payload: Mapping[str, Any]) -> None:
            append_line(evidence, payload)

        escritor = None if cfg.dry_run else _emit_evidence

        if cfg.calibration:
            casos = load_calibration(args.calibration_file)
            # A calibração também é chamada paga: entra na evidência append-only.
            painel_calibracao = run_calibration(
                client, cfg, casos, on_evidence=escritor, model_tracker=tracker
            )
            painel_calibracao["executada"] = True
            _write_json(ablation, painel_calibracao)
        else:
            painel_calibracao = _painel_vazio(executada=False)
            # Painel de outra rodada é evidência: "--no-calibration" não apaga nem finge.
            if ablation.is_file():
                painel_calibracao["painel_preservado"] = True
            else:
                _write_json(ablation, painel_calibracao)
        if cfg.require_calibration and not painel_calibracao.get("ok"):
            print(
                f"calibração reprovada: ver {ablation}; o arquivo julgado NÃO foi escrito",
                file=sys.stderr,
            )
            return 3

        engine = JudgeEngine(
            client,
            cfg,
            on_evidence=escritor,
            on_progress=(_progress_printer if cfg.progress else None),
            model_tracker=tracker,
        )
        indice = load_evidence_index(evidence, protocolo=cfg.protocolo) if args.resume else {}
        total = len(items)
        for indice_item, item in enumerate(items, start=1):
            verdict = verdict_do_resume(item, indice, engine) if args.resume else None
            if verdict is not None:
                reaproveitadas += 1
            else:
                verdict = engine.judge(item)
                if cfg.progress:
                    _progress_printer(indice_item, total, item, verdict)
            verdicts[item.qid] = verdict

        amostra = sample_qids(items, cfg.repeat_sample)
        if amostra:
            selecionados = [item for item in items if item.qid in set(amostra)]
            repeticao = engine.run(selecionados, pass_index=1)
            concordancia = {
                "n": len(amostra),
                "seed": SAMPLE_SEED,
                "qids": amostra,
                "campos": compute_agreement(amostra, verdicts, repeticao)["campos"],
                "ordem": None,
            }
            if cfg.repeat_swap:
                ordem = engine.run(selecionados, pass_index=2, swap=True)
                concordancia["ordem"] = compute_agreement(amostra, verdicts, ordem)["campos"]

        chamadas_juiz = 0 if cfg.dry_run else engine.state.logical_calls
        chamadas_calibracao = 0 if cfg.dry_run else int(painel_calibracao.get("n_chamadas") or 0)
        erros_transporte = engine.state.transport_errors
        p13_block = engine.state.resumo_p13(len(items))
        p13_block["chamadas_evidenciadas_calibracao"] = chamadas_calibracao
        p13_block["escopo"] = (
            "coorte: taxa_por_chamada usa as linhas do juiz da coorte; a calibração tem "
            "linhas próprias na mesma evidência"
        )
        estado_final = {
            "circuito_aberto": engine.state.circuit_open,
            "orcamento_esgotado": engine.state.budget_exhausted,
        }
        resultados = [_resultado_do_item(item, verdicts[item.qid]) for item in items]
        if cliente_http is not None:
            cliente_http.close()

        linhas: list[str] = []
        com_judge = 0
        na_coorte = {item.qid for item in items}
        for payload, record in zip(bruto, records, strict=True):
            if record.respondivel and record.qid not in na_coorte:
                # Respondível fora da coorte (--limit/--qids): não é medido nem escrito,
                # para o arquivo julgado não sugerir uma medição que não houve.
                continue
            verdict = verdicts.get(record.qid)
            prov = _provenance(verdict, cfg) if verdict is not None else None
            novo = apply_judge(payload, verdict, prov=prov)
            try:
                parse_record(novo, where=record.qid)
                reparseadas += 1
            except Exception as exc:
                raise SetupError(f"linha julgada inválida para {record.qid}: {exc}") from exc
            if novo.get("judge") is not None:
                com_judge += 1
            linhas.append(_json_line(novo))
        linhas_escritas = write_lines(out, linhas)

    resumo = summarize(resultados, min_n=cfg.min_n)
    julgadas = len(resultados)
    com_judge = sum(1 for resultado in resultados if resultado.tem_nota)
    sha_depois = _sha_file(sidecar)

    medido = resumo["medido"]
    media_meta = medido["answer_correctness"]["todos"].get("media")
    media_arquivo: float | None = None
    if out.is_file():
        relidos = read_records(out)
        valores = [
            float(relido.judge.answer_correctness)
            for relido in relidos
            if relido.judge is not None and relido.judge.answer_correctness is not None
        ]
        media_arquivo = sum(valores) / len(valores) if valores else None
    if media_arquivo is None or media_meta is None:
        bate = media_arquivo is None and media_meta is None
    else:
        bate = abs(media_arquivo - media_meta) <= 1e-12

    integridade = {
        "original_sha256_antes": sha_antes,
        "original_sha256_depois": sha_depois,
        "original_intacto": sha_antes == sha_depois,
        "linhas_lidas": len(records),
        "linhas_escritas": linhas_escritas,
        "reparseadas_ok": reparseadas,
        "julgadas": julgadas,
        "com_judge": com_judge,
        "teto_aritmetico": medido["answer_correctness"].get("teto_aritmetico"),
        "bate_com_agregado": bate,
    }

    modelo_gerador: str | None = None
    for record in records:
        if record.trace is not None and record.trace.model:
            modelo_gerador = str(record.trace.model)
            break

    julgamento = {
        "respondiveis": sum(1 for record in records if record.respondivel),
        "na_coorte": len(items),
        "julgadas": julgadas,
        "com_judge": com_judge,
        "parciais": sum(1 for r in resultados if r.status == "parcial"),
        "falhas": sum(1 for r in resultados if r.status == "falhou"),
        "reaproveitadas": reaproveitadas,
        "ignoradas": ignoradas,
        "n_ignoradas": len(ignoradas),
        "sem_afirmacao": sum(1 for item in items if not item.tem_afirmacao),
        "contexto_indisponivel": [
            item.qid for item in items if item.tem_afirmacao and item.contexto is None
        ],
        "contexto_truncado": [item.qid for item in items if item.contexto_truncado],
        "parcial": bool(
            estado_final["circuito_aberto"]
            or estado_final["orcamento_esgotado"]
            or any(r.status in {"parcial", "falhou"} for r in resultados)
        ),
        "circuito_aberto": estado_final["circuito_aberto"],
        "orcamento_esgotado": estado_final["orcamento_esgotado"],
        "motivos": [
            {"qid": r.qid, "motivo": (r.motivo or "sem_afirmacao")}
            for r in resultados
            if r.status in {"parcial", "falhou"}
        ],
        "sem_nota": [
            {"qid": r.qid, "campo": campo, "motivo": motivo}
            for r in resultados
            for campo, motivo in r.motivos.items()
        ],
        "suspeitas_leniencia": resumo["suspeitas_leniencia"],
        "taxa_suspeitas": resumo["taxa_suspeitas"],
        "dry_run": cfg.dry_run,
    }

    total_logicas = chamadas_juiz + preflight_calls + chamadas_calibracao
    rede: dict[str, Any] = {
        "chamadas_http": 0 if cfg.dry_run else total_logicas,
        "chamadas_logicas": 0 if cfg.dry_run else total_logicas,
        "chamadas_do_juiz": chamadas_juiz,
        "chamadas_calibracao": chamadas_calibracao,
        "preflight": preflight_calls,
        "chamadas_fake_dry_run": chamadas_juiz,
        "erros_transporte": erros_transporte,
        "retries_do_cliente": 2,
        "min_interval": cfg.min_interval,
        "zdr": cfg.zdr,
        "data_collection": cfg.data_collection,
        "preflight_modelo_servido": modelo_preflight,
        "nota": (
            "chamadas_logicas conta cada complete(); chamadas_http é piso porque o cliente "
            "retenta 429/5xx internamente"
        ),
    }
    if args.report_only:
        rede = {
            "chamadas_http": 0,
            "chamadas_logicas": 0,
            "chamadas_do_juiz": 0,
            "chamadas_calibracao": 0,
            "preflight": 0,
            "chamadas_fake_dry_run": 0,
            "erros_transporte": 0,
            "retries_do_cliente": 2,
            "min_interval": cfg.min_interval,
            "zdr": cfg.zdr,
            "data_collection": cfg.data_collection,
            "chamadas_logicas_da_rodada": ((anterior.get("rede") or {}) or {}).get(
                "chamadas_logicas"
            ),
            "nota": "--report-only não faz rede: agrega a partir do arquivo julgado",
        }

    if args.report_only:
        modelos_observados: Counter[str] = Counter(
            (juiz_anterior.get("modelo_servido") or {}).get("valores") or {}
        )
    else:
        modelos_observados = tracker.contagem() if tracker is not None else Counter()

    coorte = dict(resumo["coorte"])
    coorte.update(
        {
            "na_coorte": len(items),
            "ignoradas": len(ignoradas),
            "desfecho_desconhecido": [
                item.qid for item in items if item.desfecho == "desconhecido"
            ],
            "contexto": {
                "dispositivos_p50": None,
                "truncados": len([item for item in items if item.contexto_truncado]),
            },
        }
    )

    meta: dict[str, Any] = {
        "schema": "g6/judge/meta/v1",
        "run_id": run_id,
        "gerado_em": _now_iso(),
        "comando": _comando(args.argv),
        "report_only": bool(args.report_only),
        "entradas": {
            "sidecar": str(sidecar),
            "sidecar_sha256": sha_antes,
            "questions": str(perguntas_path),
            "questions_sha256": _sha_file(perguntas_path),
            "calibration": str(Path(args.calibration_file).expanduser().resolve()),
            "corpus": str(Path(args.corpus).expanduser().resolve()),
            "seed": str(Path(args.seed).expanduser().resolve()),
        },
        "coorte": coorte,
        "juiz": {
            "model": cfg.model,
            "modelo_gerador": modelo_gerador,
            "mesmo_modelo_do_gerador": bool(modelo_gerador and modelo_gerador == cfg.model),
            "rubric": RUBRIC_TAG,
            "rubric_id": RUBRIC_ID,
            "rubric_sha256": RUBRIC_SHA,
            "protocolo": cfg.protocolo,
            "dry_run": cfg.dry_run,
            "single_call": cfg.single_call,
            "temperature": 0,
            "max_tokens": cfg.max_tokens,
            "max_attempts": cfg.max_attempts,
            "max_calls": cfg.max_calls,
            "min_interval": cfg.min_interval,
            "max_falhas_consecutivas": cfg.max_falhas_consecutivas,
            "min_n": cfg.min_n,
            "repeat_sample": cfg.repeat_sample,
            "repeat_swap": cfg.repeat_swap,
            "repeat_seed": SAMPLE_SEED,
            "as_of": as_of.isoformat(),
            "provider": {"data_collection": cfg.data_collection, "zdr": cfg.zdr},
            "modelo_servido": {
                "observado": bool(modelos_observados),
                "valores": dict(sorted(modelos_observados.items())),
                "fonte": (
                    "campo 'model' da resposta HTTP, por chamada; a evidência grava "
                    "modelo_servido em cada linha"
                ),
                "nota": (
                    "openrouter/free é auto-roteador: o modelo servido não é o modelo pedido. "
                    "O campo abaixo é a rota; juiz.modelo_servido é o que respondeu."
                ),
            },
            "p13": p13_block,
            "calibracao": painel_calibracao,
        },
        "rede": rede,
        "julgamento": julgamento,
        "medido": medido,
        "agregados": resumo["agregados"],
        "concordancia": concordancia,
        "matrizes": resumo["matrizes"],
        "integridade": integridade,
        "nao_medido": _nao_medido(cfg, modelo_observado=bool(modelos_observados)),
        "arquivos": {
            "julgado": str(out),
            "evidencia": str(evidence),
            "meta": str(meta_out),
            "calibracao": str(ablation),
            "relatorio": str(report),
        },
        "duracao_s": round(time.monotonic() - inicio, 3),
        "versao": {"judge_run": "g6/v1", "python": sys.version.split()[0]},
    }

    _write_json(meta_out, meta)
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(render_report(meta) + "\n", encoding="utf-8")

    if not integridade["original_intacto"]:
        print(
            "o sidecar original mudou durante a rodada: artefato não confiável",
            file=sys.stderr,
        )
        return 4
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    judge_factory: Callable[..., Any] | None = None,
) -> int:
    """CLI do juiz.  judge_factory é o ponto de injeção dos testes (sem preflight)."""

    args = _parse_args(argv)
    try:
        return _run(args, judge_factory=judge_factory)
    except SetupError as exc:
        print(f"erro de setup: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"erro de setup: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
