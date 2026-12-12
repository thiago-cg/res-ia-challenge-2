"""Fachada de calculadora: a página abre disfarçada e a Zelia só carrega depois do código."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
UI = ROOT / "web" / "ui"
HTML = (UI / "index.html").read_text(encoding="utf-8")
FACHADA_JS = (UI / "scripts" / "fachada.js").read_text(encoding="utf-8")
PANICO_JS = (UI / "scripts" / "panico.js").read_text(encoding="utf-8")
DELEGACIAS_JS = (UI / "scripts" / "delegacias.js").read_text(encoding="utf-8")


def test_aba_e_app_instalado_se_chamam_calculadora() -> None:
    assert "<title>Calculadora</title>" in HTML
    assert "Zelia" not in HTML.split("</head>", 1)[0].split("<title>", 1)[1].split("</title>")[0]
    manifesto = (UI / "manifest.webmanifest").read_text(encoding="utf-8")
    assert '"name": "Calculadora"' in manifesto


def test_pagina_abre_trancada_na_calculadora() -> None:
    assert '<body class="fachada-ativa">' in HTML
    # A fachada vem antes de qualquer conteúdo da Zelia.
    assert HTML.index('id="fachada"') < HTML.index('class="topo"')


def test_zelia_so_carrega_depois_do_desbloqueio() -> None:
    scripts = re.findall(r"<script[^>]*src=\"([^\"]+)\"", HTML)
    assert scripts == ["scripts/fachada.js"]
    assert 'import("./app.js")' in FACHADA_JS
    assert 'from "./app.js"' not in FACHADA_JS


def test_saidas_rapidas_voltam_para_a_calculadora() -> None:
    for codigo in (PANICO_JS, DELEGACIAS_JS, FACHADA_JS):
        assert "voltarParaCalculadora" in codigo
    assert "google.com.br" not in PANICO_JS + DELEGACIAS_JS
    assert 'id="sair-rapido"' in HTML.split('class="topo__acoes"', 1)[1].split("</header>", 1)[0]


@pytest.mark.skipif(shutil.which("node") is None, reason="node não está disponível")
def test_calculadora_codigo_e_saida_passam_na_suite_node() -> None:
    resultado = subprocess.run(
        ["node", "--test", "tests/js/fachada.test.mjs"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert resultado.returncode == 0, resultado.stdout + resultado.stderr
    assert re.search(r"^[ \t]*[#ℹ][ \t]*fail 0[ \t]*$", resultado.stdout, re.MULTILINE)
    assert re.search(r"^[ \t]*[#ℹ][ \t]*pass [1-9]\d*[ \t]*$", resultado.stdout, re.MULTILINE)


def test_acao_primaria_do_aviso_nao_usa_texto_branco_sobre_o_laranja() -> None:
    """Branco sobre #ff9f0a dá 2,06:1; a ação primária do primeiro acesso precisa passar em AA."""
    fachada = (UI / "styles" / "fachada.css").read_text(encoding="utf-8")
    regra = re.search(r"\.calc-aviso__botao--principal\s*\{([^}]*)\}", fachada).group(1)
    assert "color: #fff" not in regra
    assert "color: var(--calc-funcao-texto)" in regra
