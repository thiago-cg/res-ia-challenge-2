"""Trilha dos agentes na tela (Semana 6): a suíte Node de trilha.js roda também no pytest."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.skipif(shutil.which("node") is None, reason="node não está disponível")
def test_trilha_passa_na_suite_node() -> None:
    resultado = subprocess.run(
        ["node", "--test", "tests/js/trilha.test.mjs"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert resultado.returncode == 0, resultado.stdout + resultado.stderr
    assert re.search(r"^[ \t]*[#ℹ][ \t]*fail 0[ \t]*$", resultado.stdout, re.MULTILINE)
    assert re.search(r"^[ \t]*[#ℹ][ \t]*pass [1-9]\d*[ \t]*$", resultado.stdout, re.MULTILINE)


def test_cliente_pede_a_trilha_nas_duas_rotas_de_conversa() -> None:
    api = (ROOT / "web" / "ui" / "scripts" / "api.js").read_text(encoding="utf-8")
    assert "message: mensagem, trace: true }" in api  # POST /chat
    assert 'message: mensagem || "",\n        trace: true,' in api  # POST /chat/imagem
