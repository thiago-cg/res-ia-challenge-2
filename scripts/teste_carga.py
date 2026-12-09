"""Teste de carga simples do /chat publicado (ex.: Render).

Simula N pessoas mandando uma pergunta ao MESMO tempo, em rodadas crescentes, e mede:
quantas respostas deram certo, quanto tempo levaram (mediana e pior caso) e quantas passariam
do limite de espera da interface (120 s).

Uso (do seu computador, na raiz do repositório):

    uv run python scripts/teste_carga.py https://calculadora-XXXX.onrender.com
    uv run python scripts/teste_carga.py https://calculadora-XXXX.onrender.com --rodadas 1 3 5 10

Cada pergunta chama o LLM de verdade e gasta créditos do OpenRouter: as rodadas padrão
(1 + 3 + 5 + 10) fazem 19 perguntas. Confira o custo depois em openrouter.ai/activity.
"""

from __future__ import annotations

import argparse
import asyncio
import statistics
import time
import uuid

import httpx

LIMITE_INTERFACE_S = 120.0

PERGUNTAS = [
    "Como pedir uma medida protetiva de urgência?",
    "O que é a Lei Maria da Penha?",
    "Meu namorado gritou comigo e não me deixa sair de casa. Isso é violência doméstica?",
    "Ele me agrediu e continua me ameaçando. Ainda dá tempo de denunciar?",
    "Quais tipos de violência a Lei Maria da Penha reconhece?",
    "Preciso de advogado para pedir medida protetiva?",
    "O que acontece se ele descumprir a medida protetiva?",
    "Meu ex divulgou fotos íntimas minhas. O que a lei diz?",
    "Violência psicológica é crime?",
    "Posso pedir medida protetiva sem registrar boletim de ocorrência?",
]


async def uma_pergunta(cliente: httpx.AsyncClient, base: str, i: int) -> tuple[bool, float, str]:
    corpo = {"session_id": f"carga-{uuid.uuid4()}", "message": PERGUNTAS[i % len(PERGUNTAS)]}
    inicio = time.perf_counter()
    try:
        resposta = await cliente.post(f"{base}/chat", json=corpo)
        duracao = time.perf_counter() - inicio
        if resposta.status_code != 200:
            return False, duracao, f"HTTP {resposta.status_code}"
        dados = resposta.json()
        if dados.get("emergencia"):
            return True, duracao, "emergência"
        if dados.get("abstencao"):
            return True, duracao, f"abstenção ({dados.get('motivo_abstencao')})"
        return True, duracao, "ok"
    except httpx.TimeoutException:
        return False, time.perf_counter() - inicio, "tempo esgotado"
    except httpx.HTTPError as erro:
        return False, time.perf_counter() - inicio, type(erro).__name__


async def rodada(base: str, pessoas: int) -> None:
    async with httpx.AsyncClient(timeout=httpx.Timeout(300.0)) as cliente:
        resultados = await asyncio.gather(*(uma_pergunta(cliente, base, i) for i in range(pessoas)))
    ok = [r for r in resultados if r[0]]
    tempos = sorted(r[1] for r in resultados)
    lentos = sum(1 for t in tempos if t > LIMITE_INTERFACE_S)
    motivos: dict[str, int] = {}
    for _, _, motivo in resultados:
        motivos[motivo] = motivos.get(motivo, 0) + 1
    print(
        f"{pessoas:>3} pessoa(s) | sucesso {len(ok)}/{pessoas} | "
        f"mediana {statistics.median(tempos):5.1f}s | pior {tempos[-1]:5.1f}s | "
        f"acima de {LIMITE_INTERFACE_S:.0f}s: {lentos} | {motivos}"
    )


async def principal() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("base", help="endereço do site, ex.: https://calculadora-xxxx.onrender.com")
    parser.add_argument("--rodadas", type=int, nargs="+", default=[1, 3, 5, 10])
    args = parser.parse_args()
    base = args.base.rstrip("/")

    async with httpx.AsyncClient(timeout=120.0) as cliente:
        print("Acordando o serviço...", flush=True)
        saude = await cliente.get(f"{base}/health")
        print(f"/health: {saude.json().get('status')}\n", flush=True)

    for pessoas in args.rodadas:
        await rodada(base, pessoas)
        await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(principal())
