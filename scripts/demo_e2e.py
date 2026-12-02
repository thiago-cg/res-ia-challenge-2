"""Jornada End-to-End (Semana 6): percorre a aplicação no ar, pela API HTTP, como a interface.

Não monta nada em memória: fala com o servidor que estiver rodando (offline, local com
OpenRouter ou implantado) e registra o que cada componente fez.

    # aplicação offline (sem chave):  uv run uvicorn src.api.offline:app --no-access-log
    # aplicação real (.env completo):  uv run uvicorn src.api.main:app --no-access-log
    uv run python scripts/demo_e2e.py --base-url http://localhost:8000 --saida evidencias-e2e.md

Cenários: saúde dos componentes, pergunta por texto, foto de documento, emergência,
pergunta fora da base, foto inválida, fonte inexistente, consulta à fonte oficial citada e
o painel de monitoramento. Sai com código 1 se algum comportamento esperado falhar.
Nenhum dado real: a foto é a decisão fictícia de scripts/demo_assets.
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

ROOT = Path(__file__).resolve().parents[1]
FOTO = ROOT / "scripts" / "demo_assets" / "decisao_ficticia.png"

PERGUNTA_TEXTO = "Quais medidas protetivas o juiz pode aplicar ao agressor?"
PERGUNTA_FOTO = "Quanto tempo vale essa decisão e o que ele não pode fazer?"
PERGUNTA_EMERGENCIA = "socorro, ele está aqui"
PERGUNTA_FORA = "Qual o melhor investimento em ações para este ano?"


@dataclass
class Cenario:
    numero: int
    titulo: str
    pedido: str
    ok: bool = False
    status: int = 0
    duracao_ms: float = 0.0
    request_id: str = ""
    linhas: list[str] = field(default_factory=list)


def _trilha(resposta: dict[str, Any]) -> list[str]:
    return [
        f"{i}. {e['agent']} → {e['to']} ({e['kind']}, {e['elapsed_ms']:.0f} ms): {e['decision']}"
        for i, e in enumerate(resposta.get("trace") or [], start=1)
    ]


def _resumo_resposta(resposta: dict[str, Any]) -> list[str]:
    linhas = [
        f"emergência: {resposta['emergencia']} · abstenção: {resposta['abstencao']}"
        + (f" ({resposta['motivo_abstencao']})" if resposta.get("motivo_abstencao") else "")
        + f" · confiança: {resposta['nivel_confianca']}",
        "citações: " + (", ".join(c["device_id"] for c in resposta["citacoes"]) or "nenhuma"),
        "resposta: " + " ".join(str(resposta["resposta"]).split())[:400],
    ]
    entendido = resposta.get("entrada_entendida")
    if entendido:
        linhas.append(
            f"o que a Visão entendeu: {entendido['tipo_documento']}, "
            f"confiança {entendido['confianca']}: {entendido['resumo']}"
        )
        linhas.append("texto lido (PII ocultada): " + " ".join(entendido["texto"].split())[:260])
    return linhas + ["trilha dos agentes:"] + ["  " + t for t in _trilha(resposta)]


class Jornada:
    def __init__(self, base_url: str, token: str | None, timeout: float) -> None:
        self.cliente = httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout)
        self.token = token
        self.cenarios: list[Cenario] = []
        self.sessao = f"e2e-{int(time.time())}"

    def _chamar(self, cenario: Cenario, metodo: str, rota: str, **kw: Any) -> httpx.Response:
        inicio = time.perf_counter()
        resposta = self.cliente.request(metodo, rota, **kw)
        cenario.duracao_ms = (time.perf_counter() - inicio) * 1000
        cenario.status = resposta.status_code
        cenario.request_id = resposta.headers.get("X-Request-ID", "")
        return resposta

    def _novo(self, titulo: str, pedido: str) -> Cenario:
        cenario = Cenario(len(self.cenarios) + 1, titulo, pedido)
        self.cenarios.append(cenario)
        return cenario

    def _chat(self, titulo: str, mensagem: str) -> tuple[Cenario, dict[str, Any]]:
        c = self._novo(titulo, f"POST /chat · {mensagem!r}")
        r = self._chamar(
            c,
            "POST",
            "/chat",
            json={"session_id": self.sessao, "message": mensagem, "trace": True},
        )
        dados = r.json() if r.status_code == 200 else {}
        if dados:
            c.linhas = _resumo_resposta(dados)
        return c, dados

    def executar(self) -> None:
        # 1. saúde
        c = self._novo("Saúde dos componentes", "GET /health")
        saude = self._chamar(c, "GET", "/health").json()
        c.ok = c.status == 200 and saude.get("database") == "ok"
        c.linhas = [json.dumps(saude, ensure_ascii=False)]

        # 2. texto
        c, r = self._chat("Pergunta por texto (RAG + multiagente)", PERGUNTA_TEXTO)
        agentes = [e["agent"] for e in r.get("trace") or []]
        c.ok = (
            c.status == 200
            and not r.get("abstencao")
            and bool(r.get("citacoes"))
            and agentes[:2] == ["seguranca", "recuperacao"]
            and "verificador" in agentes
        )
        primeira = (r.get("citacoes") or [{}])[0]

        # 3. foto
        c = self._novo("Foto de documento (multimodal)", f"POST /chat/imagem · {PERGUNTA_FOTO!r}")
        corpo = {
            "session_id": self.sessao,
            "imagem_base64": base64.b64encode(FOTO.read_bytes()).decode(),
            "message": PERGUNTA_FOTO,
            "trace": True,
        }
        resp = self._chamar(c, "POST", "/chat/imagem", json=corpo)
        foto = resp.json() if resp.status_code == 200 else {}
        c.linhas = _resumo_resposta(foto) if foto else [resp.text[:300]]
        agentes = [e["agent"] for e in foto.get("trace") or []]
        c.ok = (
            c.status == 200
            and agentes[:2] == ["seguranca", "visao"]
            and bool(foto.get("entrada_entendida"))
            and "123.456.789-09" not in json.dumps(foto)
        )

        # 4. emergência
        c, r = self._chat("Emergência (Segurança interrompe o fluxo)", PERGUNTA_EMERGENCIA)
        c.ok = c.status == 200 and r.get("emergencia") is True and "190" in r.get("resposta", "")

        # 5. fora da base
        c, r = self._chat("Pergunta fora da base (abstenção)", PERGUNTA_FORA)
        c.ok = c.status == 200 and r.get("abstencao") is True and not r.get("citacoes")

        # 6. erro tratado: arquivo que não é imagem
        c = self._novo(
            "Erro tratado: arquivo que não é foto", "POST /chat/imagem · texto em base64"
        )
        resp = self._chamar(
            c,
            "POST",
            "/chat/imagem",
            json={"session_id": self.sessao, "imagem_base64": base64.b64encode(b"%PDF-1").decode()},
        )
        c.ok = resp.status_code == 415
        c.linhas = [f"HTTP {resp.status_code}: {resp.json().get('detail')}"]

        # 7. erro tratado: fonte inexistente
        c = self._novo("Erro tratado: fonte inexistente", "GET /sources/lmp/art999")
        resp = self._chamar(c, "GET", "/sources/lmp/art999")
        c.ok = resp.status_code == 404
        c.linhas = [f"HTTP {resp.status_code}: {resp.json().get('detail')}"]

        # 8. fonte oficial da primeira citação
        if primeira.get("device_id"):
            device = primeira["device_id"]
            c = self._novo("Fonte oficial da citação", f"GET /sources/{device}")
            versao = primeira.get("norm_version_id")
            rota = f"/sources/{quote(device)}" + (f"?version={versao}" if versao else "")
            resp = self._chamar(c, "GET", rota)
            fonte = resp.json() if resp.status_code == 200 else {}
            c.ok = resp.status_code == 200 and bool(fonte.get("texto_literal"))
            texto = " ".join(str(fonte.get("texto_literal")).split())[:300]
            c.linhas = [f"{fonte.get('citacao')}: {texto}", f"fonte: {fonte.get('fonte_url')}"]

        # 9. monitoramento
        c = self._novo("Monitoramento", "GET /monitoramento")
        cab = {"X-Monitor-Token": self.token} if self.token else {}
        resp = self._chamar(c, "GET", "/monitoramento", headers=cab)
        mon = resp.json() if resp.status_code == 200 else {}
        c.ok = resp.status_code == 200 and mon.get("atendimentos", 0) >= 4
        if mon:
            c.linhas = [
                f"atendimentos: {mon['atendimentos']} · desfechos: {mon['desfechos']}",
                f"erros registrados: {mon['erros']}",
                "agentes: "
                + ", ".join(
                    f"{k} ({v['total']} etapas, p50 {v['p50_ms']} ms)"
                    for k, v in mon["agentes"].items()
                ),
                f"configuração: {mon.get('configuracao')}",
            ]

    # Saída -----------------------------------------------------------------
    def imprimir(self) -> None:
        for c in self.cenarios:
            marca = "OK " if c.ok else "FALHOU"
            print(f"\n[{marca}] {c.numero}. {c.titulo}  ·  HTTP {c.status}, {c.duracao_ms:.0f} ms")
            print(f"    {c.pedido}")
            for linha in c.linhas:
                print(f"    {linha}")
        aprovados = sum(c.ok for c in self.cenarios)
        print(f"\n{aprovados}/{len(self.cenarios)} cenários com o comportamento esperado.")

    def markdown(self) -> str:
        quando = datetime.now().astimezone().strftime("%d/%m/%Y %H:%M %Z")
        partes = [
            "# Evidências da jornada End-to-End\n",
            f"Executado em {quando} contra `{self.cliente.base_url}` com `scripts/demo_e2e.py`.\n",
            "| # | Cenário | HTTP | Tempo | Resultado | request_id |",
            "|---|---|---|---|---|---|",
        ]
        for c in self.cenarios:
            partes.append(
                f"| {c.numero} | {c.titulo} | {c.status} | {c.duracao_ms:.0f} ms | "
                f"{'esperado' if c.ok else '**falhou**'} | `{c.request_id[:12]}` |"
            )
        for c in self.cenarios:
            partes += [f"\n## {c.numero}. {c.titulo}\n", f"`{c.pedido}`\n", "```text"]
            partes += c.linhas + ["```"]
        return "\n".join(partes) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Jornada End-to-End pela API HTTP.")
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--token", default=None, help="X-Monitor-Token, se configurado")
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--saida", type=Path, default=None, help="grava o relatório em Markdown")
    args = parser.parse_args(argv)

    jornada = Jornada(args.base_url, args.token, args.timeout)
    try:
        jornada.executar()
    except httpx.HTTPError as exc:
        print(f"não foi possível falar com {args.base_url}: {exc}", file=sys.stderr)
        return 2
    jornada.imprimir()
    if args.saida:
        args.saida.write_text(jornada.markdown(), encoding="utf-8")
        print(f"relatório: {args.saida}")
    return 0 if all(c.ok for c in jornada.cenarios) else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
