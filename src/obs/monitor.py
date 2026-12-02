"""Monitoramento da aplicação integrada (Semana 6).

Junta três coisas que antes ficavam separadas:

* a trilha dos agentes (``Trace``), que só ia para a resposta quando o cliente pedia;
* o log de acesso HTTP do ``RequestContextMiddleware``;
* as falhas tratadas pelas rotas (LLM fora do ar, banco indisponível, foto recusada).

Cada atendimento vira eventos estruturados (``agente.etapa`` e ``atendimento.concluido``)
no mesmo logger JSON do projeto, e um agregado em memória alimenta ``GET /monitoramento``
e o painel ``/app/monitor.html``.

Privacidade: nada aqui recebe texto da usuária. Os campos são rota, agente, tipo da
mensagem entre agentes, decisão (frases fixas geradas pelos próprios agentes), tempos,
contagens e ``request_id``. Os eventos passam pelo mesmo filtro de ``log_event``.
"""

from __future__ import annotations

import re
import threading
import time
from collections import Counter, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from statistics import median
from typing import Any

from src.obs.logging import log_event

#: Quantas amostras de latência guardar por série (rota ou agente).
JANELA_LATENCIA = 500
#: Quantos atendimentos recentes mostrar no painel.
JANELA_RECENTES = 30


def _agora() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _p95(amostras: Iterable[float]) -> float:
    ordenadas = sorted(amostras)
    if not ordenadas:
        return 0.0
    indice = max(0, int(round(0.95 * len(ordenadas))) - 1)
    return ordenadas[indice]


@dataclass
class _Serie:
    """Contagem e latências de uma rota ou de um agente."""

    total: int = 0
    amostras: deque[float] = field(default_factory=lambda: deque(maxlen=JANELA_LATENCIA))

    def registrar(self, ms: float) -> None:
        self.total += 1
        self.amostras.append(ms)

    def resumo(self) -> dict[str, Any]:
        amostras = list(self.amostras)
        return {
            "total": self.total,
            "p50_ms": round(median(amostras), 1) if amostras else 0.0,
            "p95_ms": round(_p95(amostras), 1),
        }


#: Motivos e decisões que são códigos do sistema (``llm_indisponivel``). Com o LLM real, o
#: motivo da abstenção pode vir em texto livre escrito pelo modelo; esse texto pode
#: parafrasear a pergunta e não vira rótulo de monitoramento nem campo de log.
_CODIGO_RE = re.compile(r"[a-z0-9_]{1,64}")
MOTIVO_DO_MODELO = "motivo_do_modelo"
#: Acima disso, o trecho depois de "decisão: " é tratado como texto do modelo.
_LIMITE_DECISAO = 40


def motivo_seguro(motivo: str | None) -> str:
    if not motivo:
        return "sem_motivo"
    return motivo if _CODIGO_RE.fullmatch(motivo) else MOTIVO_DO_MODELO


def decisao_segura(decisao: object) -> str:
    """Decisões dos agentes são frases fixas; a do fechamento pode trazer o motivo do LLM."""

    texto = str(decisao or "")
    prefixo, separador, resto = texto.partition(": ")
    if separador and len(resto) > _LIMITE_DECISAO and not _CODIGO_RE.fullmatch(resto):
        return f"{prefixo}: {MOTIVO_DO_MODELO}"
    return texto


def desfecho(*, emergencia: bool, abstencao: bool, motivo: str | None) -> str:
    """Rótulo curto do resultado de um atendimento (sem texto da usuária nem do modelo)."""

    if emergencia:
        return "emergencia"
    if abstencao:
        return f"abstencao:{motivo_seguro(motivo)}"
    return "resposta"


class Monitor:
    """Agregado em memória, seguro para várias threads do servidor."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inicio = time.time()
        self._iniciado_em = _agora()
        self._http: dict[str, _Serie] = {}
        self._status: Counter[str] = Counter()
        self._agentes: dict[str, _Serie] = {}
        self._desfechos: Counter[str] = Counter()
        self._erros: Counter[str] = Counter()
        self._recentes: deque[dict[str, Any]] = deque(maxlen=JANELA_RECENTES)

    # Registro --------------------------------------------------------------
    def registrar_http(self, rota: str, status: int, ms: float) -> None:
        with self._lock:
            self._http.setdefault(rota, _Serie()).registrar(ms)
            self._status[f"{status // 100}xx"] += 1

    def registrar_erro(self, rota: str, tipo: str) -> None:
        """Falha tratada (a usuária recebeu resposta controlada) ou não tratada."""

        with self._lock:
            self._erros[f"{rota}:{tipo}"] += 1
        log_event("atendimento.erro", route=rota, error_type=tipo)

    def registrar_atendimento(
        self,
        *,
        rota: str,
        request_id: str | None,
        etapas: Iterable[Mapping[str, Any]],
        resultado: str,
        citacoes: int,
        duracao_ms: float,
    ) -> None:
        """Um atendimento concluído: um evento por etapa e um evento de fechamento."""

        etapas = list(etapas)
        caminho = [str(etapa.get("agent", "?")) for etapa in etapas]
        for ordem, etapa in enumerate(etapas, start=1):
            log_event(
                "agente.etapa",
                request_id=request_id,
                route=rota,
                step=ordem,
                agent=etapa.get("agent"),
                to=etapa.get("to"),
                kind=etapa.get("kind"),
                decision=decisao_segura(etapa.get("decision")),
                elapsed_ms=etapa.get("elapsed_ms"),
            )
        log_event(
            "atendimento.concluido",
            request_id=request_id,
            route=rota,
            outcome=resultado,
            agents=caminho,
            citation_count=citacoes,
            duration_ms=round(duracao_ms, 1),
        )
        with self._lock:
            self._desfechos[resultado] += 1
            for etapa in etapas:
                agente = str(etapa.get("agent", "?"))
                self._agentes.setdefault(agente, _Serie()).registrar(
                    float(etapa.get("elapsed_ms") or 0.0)
                )
            self._recentes.appendleft(
                {
                    "ts": _agora(),
                    "request_id": request_id,
                    "rota": rota,
                    "desfecho": resultado,
                    "agentes": caminho,
                    "citacoes": citacoes,
                    "duracao_ms": round(duracao_ms, 1),
                }
            )

    # Leitura ---------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            atendimentos = sum(self._desfechos.values())
            return {
                "iniciado_em": self._iniciado_em,
                "uptime_s": round(time.time() - self._inicio, 1),
                "atendimentos": atendimentos,
                "desfechos": dict(self._desfechos.most_common()),
                "http": {
                    "por_rota": {rota: s.resumo() for rota, s in sorted(self._http.items())},
                    "por_status": dict(sorted(self._status.items())),
                },
                "agentes": {nome: s.resumo() for nome, s in sorted(self._agentes.items())},
                "erros": dict(self._erros.most_common()),
                "recentes": list(self._recentes),
            }
