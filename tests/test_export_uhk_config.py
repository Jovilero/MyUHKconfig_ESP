"""Tests de la lógica pura del exportador (sin teclado, sin red, sin git)."""

import pytest

import export_uhk_config as exp

SHASUMS = """\
aaaa  node-v24.23.0-linux-x64.tar.xz
bbbb  node-v24.23.0-win-x64.zip
cccc  node-v24.23.0-win-x64.msi
dddd  node-v24.23.0-win-arm64.zip
"""


def test_parse_shasums_selecciona_el_fichero_exacto():
    assert exp.parse_shasums(SHASUMS, "win-x64.zip") == ("node-v24.23.0-win-x64.zip", "bbbb")
    assert exp.parse_shasums(SHASUMS, "linux-x64.tar.xz") == ("node-v24.23.0-linux-x64.tar.xz", "aaaa")


def test_parse_shasums_falla_si_no_hay_plataforma():
    with pytest.raises(exp.ExportError):
        exp.parse_shasums(SHASUMS, "darwin-arm64.tar.xz")


@pytest.mark.parametrize(
    ("system", "machine", "expected"),
    [("Windows", "AMD64", "win-x64.zip"), ("Linux", "x86_64", "linux-x64.tar.xz"),
     ("Linux", "aarch64", "linux-arm64.tar.xz")],
)
def test_node_platform_suffix(system, machine, expected):
    assert exp.node_platform_suffix(system, machine) == expected


def test_node_platform_suffix_rechaza_plataformas_desconocidas():
    with pytest.raises(exp.ExportError):
        exp.node_platform_suffix("Darwin", "arm64")


def test_lectura_estable_a_la_primera_racha():
    data, reads = exp.find_stable_read(lambda: b"abc", required=3, max_attempts=10)
    assert (data, reads) == (b"abc", 3)


def test_lectura_ignora_lecturas_corruptas_intermedias():
    # Reproduce el fallo real: con Agent abierto, algunas lecturas salen distintas.
    sequence = iter([b"bad1", b"good", b"bad2", b"good", b"good", b"good"])
    data, reads = exp.find_stable_read(lambda: next(sequence), required=3, max_attempts=10)
    assert data == b"good"
    assert reads == 6


def test_lectura_falla_si_nunca_se_estabiliza():
    counter = iter(range(100))
    with pytest.raises(exp.ExportError, match="no se estabilizaron"):
        exp.find_stable_read(lambda: str(next(counter)).encode(), required=3, max_attempts=5)


def _config(*texts):
    return {"macros": [{"macroActions": [{"macroActionType": "text", "text": t} for t in texts]}]}


def test_textos_de_macros_nuevos():
    old = _config("iddqd", "https://ultimatehackingkeyboard.com")
    new = _config("iddqd", "https://ultimatehackingkeyboard.com", "contraseña-secreta")
    assert exp.new_macro_texts(old, new) == ["contraseña-secreta"]


def test_sin_textos_nuevos_si_son_los_mismos():
    cfg = _config("iddqd")
    assert exp.new_macro_texts(cfg, cfg) == []


def test_sin_configuracion_previa_todo_texto_es_nuevo():
    assert exp.new_macro_texts(None, _config("x")) == ["x"]


def test_macros_sin_texto_no_fallan():
    assert exp.macro_texts({"macros": [{"macroActions": [{"macroActionType": "key", "scancode": 41}]}]}) == set()
    assert exp.macro_texts(None) == set()
