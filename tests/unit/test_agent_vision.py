"""Agente de Visão (Semana 5): validação, remoção de metadados, leitura e fluxo completo."""

from __future__ import annotations

import base64
import json
import struct
import zlib
from typing import Any

import httpx
import pytest

from src.agents import MultiAgentPipeline
from src.agents.vision import (
    TAMANHO_MAX_BYTES,
    ImagemInvalida,
    MockVision,
    OpenRouterVision,
    VisionAgent,
    VisionUnavailable,
    decodificar_base64,
    detectar_mime,
    dispositivo_citado,
    get_vision,
    remover_metadados,
    validar_imagem,
)
from src.api.main import LazyChatPipeline, _with_agents
from src.config import Settings
from tests.unit.test_agents import art7_pipeline
from tests.unit.test_api import FakeLLM, llm_json, make_client

# --------------------------------------------------------------------------- imagens de teste
# Montadas byte a byte: o que se testa é a estrutura dos arquivos, não a decodificação.
GPS = b"GPSLatitude-15.79"


def _seg(marcador: int, corpo: bytes) -> bytes:
    return bytes([0xFF, marcador]) + struct.pack(">H", len(corpo) + 2) + corpo


def jpeg(*, com_metadados: bool = True) -> bytes:
    partes = [b"\xff\xd8", _seg(0xE0, b"JFIF\x00\x01\x01")]
    if com_metadados:
        partes += [_seg(0xE1, b"Exif\x00\x00" + GPS), _seg(0xFE, b"comentario")]
    partes += [_seg(0xE2, b"ICC_PROFILE\x00"), _seg(0xDA, b"\x00" * 10), b"PIXELS", b"\xff\xd9"]
    return b"".join(partes)


def _chunk(tipo: bytes, dados: bytes) -> bytes:
    crc = zlib.crc32(tipo + dados) & 0xFFFFFFFF
    return struct.pack(">I", len(dados)) + tipo + dados + struct.pack(">I", crc)


def png() -> bytes:
    return b"".join(
        [
            b"\x89PNG\r\n\x1a\n",
            _chunk(b"IHDR", b"\x00" * 13),
            _chunk(b"tEXt", b"Location\x00" + GPS),
            _chunk(b"eXIf", GPS),
            _chunk(b"IDAT", b"PIXELS"),
            _chunk(b"IEND", b""),
        ]
    )


def _riff(tipo: bytes, dados: bytes) -> bytes:
    return tipo + struct.pack("<I", len(dados)) + dados + (b"\x00" if len(dados) % 2 else b"")


def webp() -> bytes:
    corpo = b"".join(
        [
            _riff(b"VP8X", bytes([0x0C]) + b"\x00" * 9),
            _riff(b"VP8 ", b"PIXELS"),
            _riff(b"EXIF", GPS),
            _riff(b"XMP ", b"<x:xmpmeta/>"),
        ]
    )
    return b"RIFF" + struct.pack("<I", 4 + len(corpo)) + b"WEBP" + corpo


def leitura(**mudancas: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "tipo_documento": "medida_protetiva",
        "legivel": True,
        "texto_extraido": (
            "Defiro as medidas protetivas do art. 7º da Lei Maria da Penha em favor de [NOME], "
            "CPF 123.456.789-09."
        ),
        "resumo": "Decisão que concede medidas protetivas.",
        "contem_pessoa_ou_lesao": False,
        "confianca": "alta",
    }
    base.update(mudancas)
    return base


class Espiao:
    """Leitor que guarda o que recebeu e devolve o texto configurado."""

    model_name = "espiao"

    def __init__(self, resposta: str | Exception) -> None:
        self.resposta = resposta
        self.recebido: list[bytes] = []

    def ler(self, imagem: bytes, mime: str, *, timeout: float = 60) -> str:
        self.recebido.append(imagem)
        if isinstance(self.resposta, Exception):
            raise self.resposta
        return self.resposta


# --------------------------------------------------------------------------- validação
@pytest.mark.parametrize(
    ("dados", "mime"),
    [(jpeg(), "image/jpeg"), (png(), "image/png"), (webp(), "image/webp"), (b"%PDF-1.7", None)],
)
def test_tipo_vem_dos_bytes(dados: bytes, mime: str | None) -> None:
    assert detectar_mime(dados) == mime


@pytest.mark.parametrize(
    ("dados", "status"),
    [
        (b"", 422),
        (b"GIF89a" + b"\x00" * 20, 415),
        (b"\xff\xd8\xff" + b"\x00" * TAMANHO_MAX_BYTES, 413),
    ],
)
def test_validacao_recusa_com_o_codigo_http_certo(dados: bytes, status: int) -> None:
    with pytest.raises(ImagemInvalida) as erro:
        validar_imagem(dados)
    assert erro.value.status == status


def test_base64_aceita_data_url_e_recusa_lixo() -> None:
    bruto = png()
    url = "data:image/png;base64," + base64.b64encode(bruto).decode()
    assert decodificar_base64(url) == bruto
    with pytest.raises(ImagemInvalida):
        decodificar_base64("isto não é base64!")


# --------------------------------------------------------------------------- metadados
def test_jpeg_perde_exif_e_comentario_e_mantem_cor_e_pixels() -> None:
    limpo = remover_metadados(jpeg(), "image/jpeg")
    assert GPS not in limpo
    assert b"comentario" not in limpo
    assert b"JFIF" in limpo and b"ICC_PROFILE" in limpo
    assert limpo.endswith(b"PIXELS\xff\xd9")
    assert limpo == jpeg(com_metadados=False)


def test_png_perde_texto_e_exif_e_mantem_os_blocos_da_imagem() -> None:
    limpo = remover_metadados(png(), "image/png")
    assert GPS not in limpo
    for tipo in (b"IHDR", b"IDAT", b"IEND"):
        assert tipo in limpo


def test_webp_perde_exif_e_xmp_e_ajusta_cabecalho() -> None:
    limpo = remover_metadados(webp(), "image/webp")
    assert GPS not in limpo and b"xmpmeta" not in limpo
    assert struct.unpack("<I", limpo[4:8])[0] == len(limpo) - 8
    assert limpo[20] & 0x0C == 0  # flags de EXIF e XMP no VP8X


def test_jpeg_truncado_e_recusado() -> None:
    with pytest.raises(ImagemInvalida):
        remover_metadados(b"\xff\xd8" + b"\xff\xe1\x40\x00Exif", "image/jpeg")


# --------------------------------------------------------------------------- agente
def test_leitura_boa_segue_para_recuperacao_sem_dados_pessoais_e_sem_gps() -> None:
    espiao = Espiao(json.dumps(leitura()))
    msg = VisionAgent(espiao).read(jpeg(), "image/jpeg")

    assert msg.kind == "entrada_normalizada"
    assert msg.recipient == "recuperacao"
    assert "123.456.789-09" not in msg.payload["leitura"].texto_extraido
    assert "[CPF]" in msg.payload["leitura"].texto_extraido
    assert GPS not in espiao.recebido[0]
    assert "art. 7" not in msg.decision  # a trilha não carrega o conteúdo


def test_json_entre_crases_e_aceito() -> None:
    msg = VisionAgent(Espiao("```json\n" + json.dumps(leitura()) + "\n```")).read(
        png(), "image/png"
    )
    assert msg.kind == "entrada_normalizada"


@pytest.mark.parametrize(
    ("resposta", "kind", "motivo"),
    [
        (
            json.dumps(leitura(contem_pessoa_ou_lesao=True, texto_extraido="")),
            "imagem_nao_analisada",
            "imagem_fora_do_escopo",
        ),
        (
            json.dumps(leitura(tipo_documento="nao_documento")),
            "imagem_nao_analisada",
            "imagem_fora_do_escopo",
        ),
        (json.dumps(leitura(confianca="baixa")), "entrada_ilegivel", "imagem_ilegivel"),
        (json.dumps(leitura(legivel=False)), "entrada_ilegivel", "imagem_ilegivel"),
        ("não consegui", "imagem_nao_analisada", "visao_indisponivel"),
        (
            json.dumps({**leitura(), "campo_inventado": 1}),
            "imagem_nao_analisada",
            "visao_indisponivel",
        ),
        (VisionUnavailable("status 503"), "imagem_nao_analisada", "visao_indisponivel"),
    ],
)
def test_leitura_que_nao_serve_para_e_diz_o_motivo(
    resposta: str | Exception, kind: str, motivo: str
) -> None:
    msg = VisionAgent(Espiao(resposta)).read(jpeg(), "image/jpeg")
    assert msg.kind == kind
    assert msg.recipient == "orquestrador"
    assert msg.payload["motivo"] == motivo


def test_sem_leitor_configurado_a_visao_fica_desligada() -> None:
    msg = VisionAgent(None).read(jpeg(), "image/jpeg")
    assert msg.payload["motivo"] == "visao_desligada"


def test_arquivo_corrompido_nao_chega_ao_provedor() -> None:
    espiao = Espiao(json.dumps(leitura()))
    msg = VisionAgent(espiao).read(b"\xff\xd8\xff\xe1\x40\x00", "image/jpeg")
    assert msg.payload["motivo"] == "imagem_ilegivel"
    assert espiao.recebido == []


# --------------------------------------------------------------------------- orquestrador
def multi_com_visao(
    resposta: str | Exception, saidas: list[str] | None = None
) -> tuple[MultiAgentPipeline, Espiao, FakeLLM]:
    llm = FakeLLM(saidas if saidas is not None else [llm_json(["lmp/art7"])])
    espiao = Espiao(resposta)
    return MultiAgentPipeline(art7_pipeline(llm), espiao), espiao, llm


def test_fluxo_completo_cita_so_a_base_e_registra_a_colaboracao() -> None:
    multi, _, llm = multi_com_visao(json.dumps(leitura()))

    saida = multi.answer_image_traced(jpeg(), "image/jpeg", "O que isso quer dizer?")

    passos = [(p.agent, p.to, p.kind) for p in saida.trace.steps]
    assert passos[:3] == [
        ("seguranca", "visao", "risco"),
        ("visao", "recuperacao", "entrada_normalizada"),
        ("recuperacao", "resposta", "evidencia"),
    ]
    assert passos[-1][2] == "resposta_final"
    assert [c.device_id for c in saida.result.answer.citacoes] == ["lmp/art7"]
    assert saida.leitura is not None
    prompt = llm.calls[0][1]
    assert "Trecho do documento enviado" in prompt
    assert "123.456.789-09" not in prompt
    trilha = json.dumps(saida.trace.to_list(), ensure_ascii=False)
    assert "Defiro" not in trilha and "O que isso" not in trilha


def test_emergencia_na_pergunta_responde_antes_de_ler_a_foto() -> None:
    multi, espiao, _ = multi_com_visao(json.dumps(leitura()), saidas=[])

    saida = multi.answer_image_traced(jpeg(), "image/jpeg", "Ele está me batendo agora")

    assert saida.result.emergencia is True
    assert espiao.recebido == []


def test_relato_de_agressao_no_documento_nao_vira_emergencia() -> None:
    texto = "Boletim: a vítima relata que ele está me batendo agora, art. 7º da Lei Maria da Penha."
    multi, _, _ = multi_com_visao(
        json.dumps(leitura(tipo_documento="boletim_ocorrencia", texto_extraido=texto))
    )

    saida = multi.answer_image_traced(jpeg(), "image/jpeg", "Esse boletim serve para quê?")

    assert saida.result.emergencia is False
    assert saida.result.answer.citacoes


def test_foto_ilegivel_pede_nova_foto_sem_chamar_a_resposta() -> None:
    multi, _, llm = multi_com_visao(json.dumps(leitura(legivel=False)), saidas=[])

    saida = multi.answer_image_traced(jpeg(), "image/jpeg")

    answer = saida.result.answer
    assert answer.abstencao and answer.motivo_abstencao == "imagem_ilegivel"
    assert "outra foto" in answer.resposta
    assert llm.calls == []


# --------------------------------------------------------------------------- API
def corpo(dados: bytes, **extra: Any) -> dict[str, Any]:
    return {"session_id": "s1", "imagem_base64": base64.b64encode(dados).decode(), **extra}


def test_endpoint_devolve_resposta_e_o_que_foi_entendido() -> None:
    multi, _, _ = multi_com_visao(json.dumps(leitura()))
    resposta = make_client(pipeline=multi).post("/chat/imagem", json=corpo(jpeg(), message="E aí?"))

    assert resposta.status_code == 200
    dados = resposta.json()
    assert dados["entrada_entendida"]["tipo_documento"] == "medida_protetiva"
    assert "[CPF]" in dados["entrada_entendida"]["texto"]
    assert [c["device_id"] for c in dados["citacoes"]] == ["lmp/art7"]
    assert dados["trace"] is None


def test_endpoint_mostra_a_trilha_so_quando_pedida() -> None:
    multi, _, _ = multi_com_visao(json.dumps(leitura()))
    resposta = make_client(pipeline=multi).post("/chat/imagem", json=corpo(jpeg(), trace=True))
    assert [p["agent"] for p in resposta.json()["trace"]][:2] == ["seguranca", "visao"]


@pytest.mark.parametrize(
    ("enviado", "status"),
    [
        (corpo(b"%PDF-1.7 documento"), 415),
        ({"session_id": "s1", "imagem_base64": "@@@"}, 422),
        (corpo(jpeg(), campo_extra=True), 422),
    ],
)
def test_endpoint_recusa_arquivo_invalido(enviado: dict[str, Any], status: int) -> None:
    multi, espiao, _ = multi_com_visao(json.dumps(leitura()))
    resposta = make_client(pipeline=multi).post("/chat/imagem", json=enviado)
    assert resposta.status_code == status
    assert espiao.recebido == []


def test_sem_camada_multiagente_a_foto_recebe_pedido_de_texto() -> None:
    lazy = LazyChatPipeline(lambda: art7_pipeline(FakeLLM([])))
    saida = lazy.answer_image_traced(jpeg(), "image/jpeg", "O que é isso?")
    assert saida.result.answer.motivo_abstencao == "visao_desligada"


# --------------------------------------------------------------------------- configuração
def test_auto_escolhe_o_leitor_pelo_provedor_de_llm() -> None:
    assert isinstance(get_vision(Settings(llm_provider="mock")), MockVision)
    assert get_vision(Settings(vision_provider="desligado")) is None
    with pytest.raises(ValueError):
        get_vision(Settings(llm_provider="openrouter", openrouter_api_key=""))


def test_visao_mal_configurada_nao_derruba_o_chat_de_texto() -> None:
    settings = Settings(llm_provider="openrouter", openrouter_api_key="", multiagent=True)
    multi = _with_agents(art7_pipeline(FakeLLM([])), settings)
    assert isinstance(multi, MultiAgentPipeline)
    assert multi.vision.read(jpeg(), "image/jpeg").payload["motivo"] == "visao_desligada"


def test_openrouter_envia_imagem_sem_metadados_com_privacidade_e_tenta_de_novo() -> None:
    pedidos: list[dict[str, Any]] = []
    respostas = iter(
        [
            httpx.Response(503),
            httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]}),
        ]
    )

    def responder(pedido: httpx.Request) -> httpx.Response:
        pedidos.append(json.loads(pedido.content))
        return next(respostas)

    cliente = OpenRouterVision(
        api_key="k",
        model_name="modelo-visao",
        backoff_base=0,
        client=httpx.Client(transport=httpx.MockTransport(responder)),
    )
    assert cliente.ler(b"\x89PNG", "image/png") == "{}"
    assert len(pedidos) == 2
    enviado = pedidos[0]
    assert enviado["provider"] == {"data_collection": "deny", "zdr": True}
    partes = enviado["messages"][1]["content"]
    assert partes[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_openrouter_erro_do_cliente_nao_insiste() -> None:
    chamadas = 0

    def responder(pedido: httpx.Request) -> httpx.Response:
        nonlocal chamadas
        chamadas += 1
        return httpx.Response(400)

    cliente = OpenRouterVision(
        api_key="k", model_name="m", client=httpx.Client(transport=httpx.MockTransport(responder))
    )
    with pytest.raises(VisionUnavailable):
        cliente.ler(b"x", "image/png")
    assert chamadas == 1


# --------------------------------------------------------------------------- consulta de busca
@pytest.mark.parametrize(
    ("texto", "esperado"),
    [
        (
            "Com fundamento no art. 22, incisos II e III, da Lei nº 11.340/2006, DEFIRO. "
            "O descumprimento configura o crime do art. 24-A da mesma lei.",
            "art. 22 da Lei nº 11.340/2006",
        ),
        ("Incurso no art. 129, § 13, do Código Penal.", "art. 129 do Código Penal"),
        ("Art. 24-A da Lei Maria da Penha.", "art. 24-A da Lei nº 11.340/2006"),
        ("Conforme o art. 5º do regimento interno.", None),
    ],
)
def test_dispositivo_citado_fica_no_nivel_do_artigo(texto: str, esperado: str | None) -> None:
    assert dispositivo_citado(texto) == esperado


def test_busca_recebe_consulta_limpa_e_a_resposta_recebe_o_trecho() -> None:
    texto = "Com fundamento no art. 7º, incisos II e III, alínea b, da Lei nº 11.340/2006, DEFIRO."
    multi, _, llm = multi_com_visao(json.dumps(leitura(texto_extraido=texto)))
    buscas: list[str] = []
    original = multi.retrieval.search

    def espiar(message: str, *args: Any, **kwargs: Any) -> Any:
        buscas.append(message)
        return original(message, *args, **kwargs)

    multi.retrieval.search = espiar  # type: ignore[method-assign]
    saida = multi.answer_image_traced(jpeg(), "image/jpeg", "O que isso quer dizer?")

    assert "Dispositivo citado no documento: art. 7 da Lei nº 11.340/2006." in buscas[0]
    assert "incisos" not in buscas[0]
    assert texto in llm.calls[0][1]
    assert [c.device_id for c in saida.result.answer.citacoes] == ["lmp/art7"]


def test_demonstracao_offline_roda_os_quatro_cenarios(capsys: pytest.CaptureFixture[str]) -> None:
    import importlib.util
    from pathlib import Path

    caminho = Path(__file__).resolve().parents[2] / "scripts" / "demo_visao.py"
    spec = importlib.util.spec_from_file_location("demo_visao", caminho)
    assert spec and spec.loader
    demo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(demo)

    assert demo.main([]) == 0
    saida = capsys.readouterr().out
    assert "citações: ['lmp/art22']" in saida
    assert "emergência: True" in saida
    assert "motivo: imagem_fora_do_escopo" in saida
    assert "motivo: imagem_ilegivel" in saida
    assert "123.456.789-09" not in saida
