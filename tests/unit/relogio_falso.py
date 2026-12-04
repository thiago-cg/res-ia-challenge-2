"""Relogio falso compartilhado pelos testes de latencia (E4.3).

Cada trecho medido consome duas leituras (``inicio``, ``fim``): a lista dada ao
``RelogioFalso`` e a duracao, em segundos, do trecho de mesma ordem.  Fracoes
exatas de segundo (0.125, 0.5, 2.0...) mantem os milissegundos esperados sem
erro de ponto flutuante.  Ler alem da lista devolve o ultimo instante: um teste
que dependa de mais leituras falha pelo valor esperado, nao por excecao.
"""

from __future__ import annotations

from collections.abc import Sequence


class RelogioFalso:
    def __init__(self, duracoes: Sequence[float]) -> None:
        passos: list[float] = []
        for duracao in duracoes:
            passos.extend([duracao, 0.0])
        self._passos = passos
        self._agora = 0.0
        self.chamadas = 0

    def __call__(self) -> float:
        instante = self._agora
        if self.chamadas < len(self._passos):
            self._agora += self._passos[self.chamadas]
        self.chamadas += 1
        return instante
