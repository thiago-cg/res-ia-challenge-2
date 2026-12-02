"""IDs de dispositivo que escapam para o texto da resposta (achado da Semana 6).

Com o LLM real, a resposta às vezes trazia "(lmp/art1/cpt)" no meio do texto: o prompt pede
que toda afirmação seja ligada a um device_id, e o modelo escrevia o código também na prosa.
O prompt v3 pede o nome do dispositivo; esta limpeza é a segunda camada, determinística.

Só some o que é ID de um dispositivo desta resposta (recuperado). Parênteses com texto
comum, como "(Lei nº 11.340/2006)", ficam como estão.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

#: Forma de um device_id: minúsculas, dígitos e hífen, com ao menos um "/" (lmp/art5/cpt),
#: ou um ID sem barra que esteja na lista conhecida (stj-sum-542).
_TOKEN = r"[a-z0-9][a-z0-9-]*(?:/[a-z0-9-]+)*"
_PARENTESES_RE = re.compile(rf"\s*\(\s*({_TOKEN}(?:\s*[,;]\s*(?:e\s+)?{_TOKEN})*)\s*\)")
_SOLTO_RE = re.compile(rf"(?<![\w/]){_TOKEN}(?![\w/])")
_SEPARADOR_RE = re.compile(r"\s*[,;]\s*(?:e\s+)?")


def remover_ids_do_texto(texto: str, rotulos: Mapping[str, str]) -> str:
    """Tira IDs conhecidos do texto.

    ``(lmp/art1/cpt)`` ou ``(lmp/art5/cpt; lmp/art6)`` saem inteiros quando todos os itens
    são IDs conhecidos. Um ID solto no meio da frase vira o rótulo do dispositivo (o mesmo
    nome que a usuária vê em "Fontes verificadas").
    """

    if not texto or not rotulos:
        return texto

    def _parenteses(match: re.Match[str]) -> str:
        itens = [item for item in _SEPARADOR_RE.split(match.group(1)) if item]
        return "" if itens and all(item in rotulos for item in itens) else match.group(0)

    limpo = _PARENTESES_RE.sub(_parenteses, texto)

    def _solto(match: re.Match[str]) -> str:
        token = match.group(0)
        return rotulos.get(token, token) if "/" in token or token in rotulos else token

    return _SOLTO_RE.sub(_solto, limpo)
