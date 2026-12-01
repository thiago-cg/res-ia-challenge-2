"""Foto anexada (Semana 5): a suíte Node de anexo.js, cofre e relatório roda também no pytest."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.skipif(shutil.which("node") is None, reason="node não está disponível")
def test_anexo_cofre_e_relatorio_passam_na_suite_node() -> None:
    resultado = subprocess.run(
        ["node", "--test", "tests/js/anexo.test.mjs"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert resultado.returncode == 0, resultado.stdout + resultado.stderr
    assert re.search(r"^[ \t]*[#ℹ][ \t]*fail 0[ \t]*$", resultado.stdout, re.MULTILINE)
    assert re.search(r"^[ \t]*[#ℹ][ \t]*pass [1-9]\d*[ \t]*$", resultado.stdout, re.MULTILINE)
