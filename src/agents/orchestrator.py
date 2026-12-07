"""Orchestrator: sequences the agents, applies the review loop, keeps the trace.

Flow (see docs/12-arquitetura-multiagente.md):

    [foto] Segurança (na pergunta) ─▶ Visão ──sem leitura──▶ pedido de nova foto (fim)
                                        │ texto do documento + pergunta
                                        ▼
    Segurança ──emergência──▶ resposta de emergência (fim)
        │ liberado
        ▼
    Recuperação ──sem base──▶ abstenção (fim)
        │ evidência
        ▼
    Resposta ◀──feedback── Verificador     (no máximo 2 tentativas)
        │ rascunho ──────────▶ │ aprovado ▶ resposta final
                               │ reprovado ▶ abstenção segura

The control flow mirrors ``LegalRAGPipeline._generate`` so answers are
identical; what changes is that each step is owned by one agent and every
hand-over is recorded.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from src.agents.answer import AnswerAgent, Draft
from src.agents.base import ORCHESTRATOR, AgentMessage, Trace
from src.agents.retrieval import RetrievalAgent
from src.agents.safety import SafetyAgent
from src.agents.verifier import Verdict, VerifierAgent
from src.agents.vision import (
    PERGUNTA_PADRAO,
    LeituraImagem,
    VisionAgent,
    VisionClient,
    compor_mensagem,
    consulta_de_busca,
    resposta_sem_leitura,
)
from src.contracts import QueryFacts
from src.generate.prompt import rendered_device_ids
from src.retrieve.query import default_facts

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 2


@dataclass(frozen=True)
class TracedResult:
    result: Any  # PipelineResult
    trace: Trace


@dataclass(frozen=True)
class TracedImageResult:
    result: Any  # PipelineResult
    trace: Trace
    #: O que a Visão entendeu da foto (sem dados pessoais), para mostrar à usuária.
    leitura: LeituraImagem | None = None


class MultiAgentPipeline:
    """Drop-in replacement for ``LegalRAGPipeline`` with visible collaboration."""

    def __init__(
        self, pipeline: Any, vision: VisionClient | None = None, *, vision_timeout: float = 60
    ) -> None:
        self.pipeline = pipeline
        self.vision = VisionAgent(vision, timeout=vision_timeout)
        self.safety = SafetyAgent()
        self.retrieval = RetrievalAgent(pipeline)
        self.answerer = AnswerAgent(pipeline)
        self.verifier = VerifierAgent(pipeline)

    @property
    def agents(self) -> list[Any]:
        return [self.safety, self.vision, self.retrieval, self.answerer, self.verifier]

    # ChatPipeline protocol -------------------------------------------------
    def answer(self, message: str, facts: QueryFacts | None = None) -> Any:
        return self.answer_traced(message, facts).result

    def answer_traced(self, message: str, facts: QueryFacts | None = None) -> TracedResult:
        trace = Trace()
        trace.start()
        pipeline = self.pipeline

        # 1. Safety --------------------------------------------------------
        risk = self.safety.assess(message, trace_id=trace.trace_id)
        trace.record(risk)
        if risk.kind == "emergencia":
            result = pipeline._result(risk.payload["answer"], emergencia=True)
            return TracedResult(result, trace)

        return TracedResult(self._from_retrieval(message, facts, trace), trace)

    def answer_image_traced(
        self,
        imagem: bytes,
        mime: str,
        pergunta: str = "",
        facts: QueryFacts | None = None,
    ) -> TracedImageResult:
        """Foto de documento: Segurança na pergunta, Visão, e o resto do fluxo como no texto.

        A Segurança olha só as palavras da usuária. O texto de um boletim de ocorrência narra
        agressões passadas, e tratá-lo como pedido de socorro trocaria toda resposta sobre o
        documento pela tela de emergência.
        """

        trace = Trace()
        trace.start()
        pipeline = self.pipeline
        pergunta = pergunta.strip() or PERGUNTA_PADRAO

        risk = self.safety.assess(pergunta, trace_id=trace.trace_id, next_agent=self.vision.name)
        trace.record(risk)
        if risk.kind == "emergencia":
            return TracedImageResult(
                pipeline._result(risk.payload["answer"], emergencia=True), trace
            )

        lido = self.vision.read(imagem, mime, trace_id=trace.trace_id)
        trace.record(lido)
        if lido.kind != "entrada_normalizada":
            motivo = lido.payload["motivo"]
            self._final(trace, f"sem análise da imagem: {motivo}")
            return TracedImageResult(
                pipeline._result(resposta_sem_leitura(motivo), emergencia=False),
                trace,
                lido.payload.get("leitura"),
            )

        leitura: LeituraImagem = lido.payload["leitura"]
        result = self._from_retrieval(
            compor_mensagem(pergunta, leitura),
            facts,
            trace,
            search=consulta_de_busca(pergunta, leitura),
        )
        return TracedImageResult(result, trace, leitura)

    def _from_retrieval(
        self, message: str, facts: QueryFacts | None, trace: Trace, *, search: str | None = None
    ) -> Any:
        """Recuperação e o laço Resposta ⇄ Verificador.

        ``search`` é o texto da busca quando ele difere do que o Agente de Resposta lê (foto:
        a busca recebe uma consulta limpa; a resposta, o trecho do documento).
        """

        pipeline = self.pipeline

        # 2. Retrieval -----------------------------------------------------
        found = self.retrieval.search(search or message, facts, trace_id=trace.trace_id)
        trace.record(found)
        evidence = found.payload["evidence"]
        if found.kind == "sem_evidencia":
            self._final(trace, f"abstenção: {evidence.abstain_reason}")
            return pipeline._abstain(evidence.abstain_reason)

        # 3-4. Answer <-> Verifier loop ------------------------------------
        return self._write_and_verify(message, evidence, trace)

    # Internals -------------------------------------------------------------
    def _write_and_verify(self, message: str, evidence: Any, trace: Trace) -> Any:
        pipeline = self.pipeline
        devices = list(evidence.devices)
        retrieved_ids = tuple(item.device_id for item in devices)
        facts = evidence.facts or default_facts()
        prompt = self.answerer.build_prompt(message, facts, evidence.subquestions, devices)
        # Same framing as the prompt above: a long question, facts and
        # subquestions spend header tokens and trim devices.  The verifier may
        # only charge what this prompt rendered.
        context_ids = rendered_device_ids(
            devices,
            pergunta=message,
            fatos=facts,
            subperguntas=list(evidence.subquestions),
            max_devices=pipeline.settings.max_devices,
            max_context_tokens=pipeline.settings.max_context_tokens,
        )

        for attempt in range(1, MAX_ATTEMPTS + 1):
            drafted = self.answerer.draft(prompt, devices, attempt=attempt, trace_id=trace.trace_id)
            trace.record(drafted)
            draft: Draft = drafted.payload["draft"]

            if draft.status == "llm_indisponivel":
                return self._end(trace, pipeline._safe_answer(devices, "llm_indisponivel"))
            if draft.status in ("saida_invalida", "citacao_invalida"):
                if attempt == 1:
                    prompt = self.answerer.with_feedback(prompt, draft.feedback or "")
                    continue
                return self._end(trace, pipeline._safe_answer(devices, draft.status))
            if draft.status == "erro":
                return self._end(
                    trace, pipeline._abstain("erro_recuperacao", retrieved_ids=retrieved_ids)
                )
            if draft.status == "abstencao":
                return self._end(
                    trace,
                    pipeline._result(draft.answer, emergencia=False, retrieved_ids=retrieved_ids),
                )

            if draft.answer is None:  # status "ok" always carries an answer
                return self._end(
                    trace, pipeline._abstain("erro_recuperacao", retrieved_ids=retrieved_ids)
                )
            checked = self.verifier.check(
                draft.answer,
                devices,
                attempt=attempt,
                trace_id=trace.trace_id,
                context_ids=context_ids,
            )
            trace.record(checked)
            verdict: Verdict = checked.payload["verdict"]

            if verdict.action == "error":
                return self._end(
                    trace, pipeline._abstain("erro_recuperacao", retrieved_ids=retrieved_ids)
                )
            if verdict.action == "accept":
                return self._end(
                    trace,
                    pipeline._result(
                        draft.answer,
                        emergencia=False,
                        retrieved_ids=retrieved_ids,
                        claims_supported=verdict.claims_supported,
                    ),
                )
            if verdict.action == "regenerate" and attempt == 1:
                prompt = self.answerer.with_feedback(prompt, "; ".join(verdict.issues))
                continue
            return self._end(
                trace, pipeline._abstain("verificacao_falhou", retrieved_ids=retrieved_ids)
            )

        return self._end(trace, pipeline._safe_answer(devices, "nao_foi_possivel_gerar"))

    def _end(self, trace: Trace, result: Any) -> Any:
        answer = result.answer
        if answer.abstencao:
            self._final(trace, f"abstenção: {answer.motivo_abstencao}")
        else:
            self._final(trace, f"resposta entregue com {len(answer.citacoes)} citação(ões)")
        return result

    def _final(self, trace: Trace, decision: str) -> None:
        trace.record(
            AgentMessage(
                sender=ORCHESTRATOR,
                recipient="usuaria",
                kind="resposta_final",
                decision=decision,
                trace_id=trace.trace_id,
            )
        )
