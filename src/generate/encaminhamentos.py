"""Encaminhamentos no formato que a interface entende (achado da Semana 6).

O schema do LLM aceita qualquer objeto em ``encaminhamentos``. Com o modelo real vieram
chaves que a interface não conhece, e a tela mostrou três cartões "Rede de apoio" vazios.
O prompt v4 pede ``{"tipo", "descricao"}``; esta função é a segunda camada: traduz chaves
comuns, aproveita o texto que vier em outras chaves e tira repetições.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

_CHAVES_TIPO = ("tipo", "servico", "serviço", "nome", "orgao", "órgão", "instituicao", "canal")
_CHAVES_DESCRICAO = (
    "descricao",
    "descrição",
    "quando",
    "observacao",
    "orientacao",
    "motivo",
    "como",
    "texto",
    "detalhe",
)
_CHAVES_CONTATO = ("contato", "telefone", "numero", "número")


def _texto(valor: Any) -> str:
    if isinstance(valor, bool) or not isinstance(valor, (str, int)):
        return ""
    return str(valor).strip()


def _primeiro(item: Mapping[str, str], chaves: Iterable[str]) -> tuple[str, str]:
    for chave in chaves:
        if item.get(chave):
            return chave, item[chave]
    return "", ""


def normalizar_encaminhamentos(itens: Iterable[Any]) -> list[dict[str, str]]:
    saida: list[dict[str, str]] = []
    vistos: set[tuple[str, str]] = set()
    for bruto in itens:
        if not isinstance(bruto, Mapping):
            continue
        item = {str(chave).strip().lower(): _texto(valor) for chave, valor in bruto.items()}
        item = {chave: valor for chave, valor in item.items() if valor}
        if not item:
            continue

        chave_tipo, tipo = _primeiro(item, _CHAVES_TIPO)
        chave_desc, descricao = _primeiro(item, _CHAVES_DESCRICAO)
        chave_contato, contato = _primeiro(item, _CHAVES_CONTATO)
        usadas = {chave_tipo, chave_desc, chave_contato}
        restantes = [valor for chave, valor in item.items() if chave not in usadas]
        if not tipo and restantes:
            tipo = restantes.pop(0)
        if not descricao and restantes:
            descricao = " · ".join(restantes)
        if not tipo and not descricao:
            continue

        identidade = (tipo.lower(), contato)
        if identidade in vistos:
            continue
        vistos.add(identidade)
        normalizado = {"tipo": tipo, "descricao": descricao}
        if contato:
            normalizado["contato"] = contato
        saida.append(normalizado)
    return saida
