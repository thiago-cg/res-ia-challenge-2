"""Demonstração do Agente de Visão (Semana 5).

Mostra, para cada cenário, a trilha de colaboração entre os agentes e o que a Visão entendeu:

1. foto de decisão de medida protetiva -> Segurança → Visão → Recuperação → Resposta ⇄ Verificador
2. foto com pedido de socorro          -> Segurança interrompe antes de a foto ser lida
3. foto de lesão                        -> Visão recusa: não analisa pessoas nem lesões
4. foto ilegível                        -> Visão pede outra foto; nenhuma resposta é inventada

Dois modos:

    # Offline (padrão): base, LLM e leitura da foto simulados. Roda sem Docker nem chave.
    uv run python scripts/demo_visao.py

    # Real: Postgres, LLM e modelo de visão do .env, com a foto fictícia de demo_assets/
    # (ou outra, com --imagem). Roda os cenários 1 e 2, que dependem só da foto enviada.
    uv run python scripts/demo_visao.py --real [--imagem caminho.jpg]

A foto de exemplo é um documento fictício. Nenhuma mensagem nem imagem é gravada.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.agents import MultiAgentPipeline, TracedImageResult  # noqa: E402
from src.agents.vision import MockVision, VisionClient, validar_imagem  # noqa: E402

FOTO_EXEMPLO = ROOT / "scripts" / "demo_assets" / "decisao_ficticia.png"
PERGUNTA = "Quanto tempo vale essa decisão e o que ele não pode fazer?"
SOCORRO = "Ele está me ameaçando agora, preciso de ajuda."

# O que um modelo de visão devolveria para cada foto. A do cenário 1 copia o documento
# fictício, com um CPF que escapou dos marcadores: a segunda barreira (redact_pii) o remove.
LEITURA_DECISAO: dict[str, Any] = {
    "tipo_documento": "medida_protetiva",
    "legivel": True,
    "texto_extraido": (
        "DECISÃO · MEDIDAS PROTETIVAS DE URGÊNCIA. Requerente: [NOME], CPF 123.456.789-09. "
        "Requerido: [NOME]. Com fundamento no art. 22, incisos II e III, da Lei nº 11.340/2006 "
        "(Lei Maria da Penha), DEFIRO: a) afastamento do requerido do lar; b) proibição de "
        "aproximação da requerente, limite mínimo de 300 metros; c) proibição de contato por "
        "qualquer meio. As medidas vigoram pelo prazo de 90 dias, podendo ser prorrogadas."
    ),
    "resumo": "Decisão judicial que concede medidas protetivas de urgência por 90 dias.",
    "contem_pessoa_ou_lesao": False,
    "confianca": "alta",
}
LEITURA_LESAO: dict[str, Any] = {
    "tipo_documento": "nao_documento",
    "legivel": False,
    "texto_extraido": "",
    "resumo": "",
    "contem_pessoa_ou_lesao": True,
    "confianca": "alta",
}
LEITURA_BORRADA: dict[str, Any] = {
    "tipo_documento": "outro_documento",
    "legivel": False,
    "texto_extraido": "PODER JUD... DEC...",
    "resumo": "Documento fora de foco.",
    "contem_pessoa_ou_lesao": False,
    "confianca": "baixa",
}


def _banner(texto: str) -> None:
    print("\n" + "=" * 78)
    print(texto)
    print("=" * 78)


def _mostrar(saida: TracedImageResult, pergunta: str) -> None:
    print(f"Pergunta junto com a foto: {pergunta}\n")
    print("Colaboração entre os agentes:")
    for numero, passo in enumerate(saida.trace.steps, start=1):
        print(
            f"  {numero}. [{passo.agent}] → [{passo.to}]  ({passo.kind}, {passo.elapsed_ms:.0f} ms)"
            f"\n     {passo.decision}"
        )
    if saida.leitura is not None:
        print("\nO que a Visão entendeu (dados pessoais ocultados):")
        print(f"  tipo: {saida.leitura.tipo_documento}  |  confiança: {saida.leitura.confianca}")
        print(f"  resumo: {saida.leitura.resumo}")
        print(f"  texto: {saida.leitura.texto_extraido[:220]}…")
    answer = saida.result.answer
    print("\nResultado:")
    print(f"  emergência: {saida.result.emergencia}  |  abstenção: {answer.abstencao}")
    if answer.motivo_abstencao:
        print(f"  motivo: {answer.motivo_abstencao}")
    print(f"  citações: {[c.device_id for c in answer.citacoes]}")
    print("  resposta: " + answer.resposta.strip().replace("\n", "\n            ")[:600])


# --------------------------------------------------------------------------- offline
def pipeline_offline(leitor: VisionClient | None = None) -> MultiAgentPipeline:
    """Base com o art. 22 da Lei Maria da Penha e um LLM que responde citando-o."""

    from datetime import date

    from src.api.main import LegalRAGPipeline

    linha = {
        "device_id": "lmp/art22",
        "norm_version_id": 1,
        "norm_id": "lmp",
        "artigo_id": "lmp/art22",
        "texto_literal": (
            "Art. 22. Constatada a prática de violência doméstica e familiar contra a mulher, "
            "nos termos desta Lei, o juiz poderá aplicar, de imediato, ao agressor, em conjunto "
            "ou separadamente, entre outras, as seguintes medidas protetivas de urgência: [...] "
            "II - afastamento do lar, domicílio ou local de convivência com a ofendida; "
            "III - proibição de determinadas condutas, entre as quais: a) aproximação da "
            "ofendida, de seus familiares e das testemunhas, fixando o limite mínimo de "
            "distância entre estes e o agressor; b) contato com a ofendida, seus familiares e "
            "testemunhas por qualquer meio de comunicação;"
        ),
        "contexto": "Lei Maria da Penha, Capítulo II, Seção II.",
        "citacao": "Lei nº 11.340/2006, art. 22",
        "vigencia_status": "vigente",
        "vigencia_inicio": date(2006, 8, 7),
        "vigencia_fim": None,
        "fonte_url": "https://www.planalto.gov.br/ccivil_03/_ato2004-2006/2006/lei/l11340.htm",
    }

    class Base:
        def get_device_version(self, device_id: str, norm_version_id: int) -> Any:
            return linha if (device_id, norm_version_id) == ("lmp/art22", 1) else None

        def get_device_version_on(self, device_id: str, on_date: date) -> Any:
            return linha if device_id == "lmp/art22" else None

        def get_current_version_id(self, device_id: str, data_fato: date | None = None) -> Any:
            return 1 if device_id == "lmp/art22" else None

        def find(self, norm_id: str, artigo_id: str) -> Any:
            if (norm_id, artigo_id) == ("lmp", "lmp/art22"):
                return {"device_id": "lmp/art22", "norm_id": "lmp", "artigo_id": "lmp/art22"}
            return None

        def lookup(self, artigo_id: str, norm_version_id: int) -> Any:
            return self.get_device_version(artigo_id, norm_version_id)

        def get_data_atualizacao_base(self) -> str:
            return "2026-11-16"

    class LLM:
        model_name = "demo"
        version = "offline"

        def complete(self, system: str, user: str, *, timeout: float = 30) -> str:
            return json.dumps(
                {
                    "resposta": (
                        "A decisão aplica medidas protetivas previstas na Lei Maria da Penha: o "
                        "afastamento dele da casa e a proibição de se aproximar de você ou de "
                        "falar com você por qualquer meio. Segundo o documento, elas valem por "
                        "90 dias e podem ser prorrogadas se você pedir. Se ele descumprir, "
                        "ligue 190."
                    ),
                    "citacoes": [
                        {
                            "device_id": "lmp/art22",
                            "afirmacao": "O juiz pode afastar o agressor do lar e proibir "
                            "aproximação e contato.",
                        }
                    ],
                    "proximos_passos": [
                        "Guardar a decisão na Pasta segura e levar uma cópia sempre com você.",
                        "Procurar a Defensoria Pública para pedir prorrogação antes do prazo.",
                    ],
                    "encaminhamentos": [],
                    "premissas": ["O prazo de 90 dias foi lido no documento enviado."],
                    "nivel_confianca": "alto",
                    "abstencao": False,
                    "motivo_abstencao": None,
                }
            )

    class SemBusca:
        def search(self, query: str, limit: int, data_fato: date | None = None) -> list[Any]:
            return []

    pipeline = LegalRAGPipeline(
        repo=Base(), llm=LLM(), dense=SemBusca(), fts=SemBusca(), data_atualizacao_base="2026-11-16"
    )
    return MultiAgentPipeline(pipeline, leitor or MockVision(LEITURA_DECISAO))


def _cenarios_offline(foto: bytes, mime: str) -> None:
    cenarios: list[tuple[str, dict[str, Any], str]] = [
        ("1. Foto de decisão de medida protetiva", LEITURA_DECISAO, PERGUNTA),
        ("2. Foto enviada com pedido de socorro", LEITURA_DECISAO, SOCORRO),
        ("3. Foto de lesão", LEITURA_LESAO, "Isso conta como prova?"),
        ("4. Foto ilegível", LEITURA_BORRADA, PERGUNTA),
    ]
    for titulo, leitura, pergunta in cenarios:
        _banner(titulo)
        multi = pipeline_offline(MockVision(leitura))
        _mostrar(multi.answer_image_traced(foto, mime, pergunta), pergunta)


# --------------------------------------------------------------------------- real
def _cenarios_reais(foto: bytes, mime: str) -> None:
    from src.api.main import _with_agents, build_default_pipeline
    from src.config import get_settings

    settings = get_settings()
    multi = _with_agents(build_default_pipeline(settings, None), settings)
    if not isinstance(multi, MultiAgentPipeline):
        raise SystemExit("MULTIAGENT=false no .env: o Agente de Visão não está ativo.")
    print(f"Modelo de visão: {getattr(multi.vision._client, 'model_name', 'desligado')}")
    for titulo, pergunta in (
        ("1. Foto de documento", PERGUNTA),
        ("2. Foto enviada com pedido de socorro", SOCORRO),
    ):
        _banner(titulo)
        _mostrar(multi.answer_image_traced(foto, mime, pergunta), pergunta)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--real", action="store_true", help="usa a base, o LLM e a visão do .env")
    parser.add_argument("--imagem", type=Path, default=FOTO_EXEMPLO, help="foto JPEG/PNG/WebP")
    args = parser.parse_args(argv)

    foto = args.imagem.read_bytes()
    mime = validar_imagem(foto)
    _banner(
        "ZELIA — Agente de Visão ("
        + ("modo real" if args.real else "modo offline, leitura da foto simulada")
        + f")\nFoto: {args.imagem.name} ({mime}, {len(foto) // 1024} KB)"
    )
    if args.real:
        _cenarios_reais(foto, mime)
    else:
        _cenarios_offline(foto, mime)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
