"""Tests del exportador: lógica pura y flujo de git con repositorios temporales (sin red ni teclado)."""

import argparse
import io
import json
import subprocess
import urllib.request
from pathlib import Path

import pytest

import export_uhk_config as exp

SHASUMS = """\
aaaa  node-v24.23.0-linux-x64.tar.xz
bbbb  node-v24.23.0-win-x64.zip
cccc  node-v24.23.0-win-x64.msi
dddd  node-v24.23.0-win-arm64.zip
"""


# --------------------------------------------------------------------------- lógica pura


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


def test_all_strings_recorre_todo_el_json_salvo_campos_volatiles():
    config = {"name": "a", "macros": [{"cmd": "b", "n": 3}], "lastSaveFirmwareTag": "x/v1", "k": {"deep": ["c"]}}
    assert exp.all_strings(config) == {"a", "b", "c"}


def test_new_strings_detecta_texto_libre_en_cualquier_campo():
    old = {"macros": [{"macroActions": [{"text": "iddqd"}]}]}
    new = {"macros": [{"macroActions": [{"text": "iddqd"}, {"command": "type contraseña-secreta"}]}]}
    assert exp.new_strings(old, new) == ["type contraseña-secreta"]


def test_new_strings_ignora_cambios_de_version_del_firmware():
    old = {"lastSaveFirmwareTag": "UltimateHackingKeyboard/firmware/v18.0.3"}
    new = {"lastSaveFirmwareTag": "UltimateHackingKeyboard/firmware/v18.0.5"}
    assert exp.new_strings(old, new) == []


def test_sin_configuracion_previa_todo_texto_es_nuevo():
    assert exp.new_strings(None, {"a": "x"}) == ["x"]


def test_reads_menor_que_dos_se_rechaza():
    with pytest.raises(argparse.ArgumentTypeError):
        exp.positive_int_at_least_two("1")
    assert exp.positive_int_at_least_two("3") == 3


def test_default_cache_dir_respeta_la_variable_de_entorno(monkeypatch, tmp_path):
    monkeypatch.setenv("UHK_TOOLS_CACHE", str(tmp_path / "mi-cache"))
    assert exp.default_cache_dir() == tmp_path / "mi-cache"


def test_mensaje_de_commit_incluye_firmware_y_recuento():
    config = {"lastSaveFirmwareTag": "UltimateHackingKeyboard/firmware/v18.0.3", "userConfigMajorVersion": 15,
              "userConfigMinorVersion": 0, "userConfigPatchVersion": 0, "keymaps": [1, 2], "macros": [1]}
    message = exp.build_commit_message(config, reads=3)
    assert message.startswith("chore(config): actualiza la configuración del UHK (firmware v18.0.3)")
    assert "3 lecturas" in message and "2 keymaps y 1 macros" in message


# --------------------------------------------------------------------------- descarga


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_descarga_con_hash_incorrecto_no_deja_ficheros(monkeypatch, tmp_path):
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: FakeResponse(b"contenido"))
    destination = tmp_path / "node.zip"
    with pytest.raises(exp.ExportError, match="SHA256 incorrecto"):
        exp.download_verified("https://ejemplo.invalid/node.zip", destination, "0" * 64)
    assert list(tmp_path.iterdir()) == []


def test_descarga_con_hash_correcto_se_conserva(monkeypatch, tmp_path):
    import hashlib

    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: FakeResponse(b"contenido"))
    destination = tmp_path / "node.zip"
    exp.download_verified("https://ejemplo.invalid/node.zip", destination, hashlib.sha256(b"contenido").hexdigest())
    assert destination.read_bytes() == b"contenido"
    assert [p.name for p in tmp_path.iterdir()] == ["node.zip"]


def test_node_a_medias_no_cuenta_como_instalado(tmp_path):
    node_root = tmp_path / "node" / "node-v24.1.0-win-x64"
    node_root.mkdir(parents=True)
    exp.node_executable(node_root).parent.mkdir(parents=True, exist_ok=True)
    exp.node_executable(node_root).write_text("", encoding="utf-8")  # ejecutable sin marcador .complete
    assert exp.cached_node(tmp_path) is None
    (node_root / ".complete").write_text("ok", encoding="utf-8")
    assert exp.cached_node(tmp_path) == exp.node_executable(node_root)


# --------------------------------------------------------------------------- flujo de git


def sh(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def make_config(*texts: str, firmware: str = "v18.0.3") -> dict:
    return {
        "userConfigMajorVersion": 15, "userConfigMinorVersion": 0, "userConfigPatchVersion": 0,
        "lastSaveFirmwareTag": f"UltimateHackingKeyboard/firmware/{firmware}",
        "keymaps": [{"abbreviation": "QWR"}],
        "macros": [{"macroActions": [{"macroActionType": "text", "text": t} for t in texts]}],
    }


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """Repo local con un remoto bare, sin plantillas ni hooks globales, apuntando el módulo a él."""
    remote = tmp_path / "remote.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "--template=", "-b", "master", str(remote)], check=True,
                   capture_output=True)
    subprocess.run(["git", "init", "--template=", "-b", "master", str(work)], check=True, capture_output=True)
    for key, value in (("user.name", "Test"), ("user.email", "test@example.invalid"), ("commit.gpgsign", "false")):
        sh(work, "config", key, value)
    sh(work, "remote", "add", "origin", str(remote))
    output = work / "UserConfiguration.json"
    output.write_text(json.dumps(make_config("iddqd"), indent=2) + "\n", encoding="utf-8", newline="\n")
    sh(work, "add", "UserConfiguration.json")
    sh(work, "commit", "-q", "-m", "inicial")
    sh(work, "push", "-q", "-u", "origin", "master")
    monkeypatch.setattr(exp, "REPO_ROOT", work)
    monkeypatch.setattr(exp, "OUTPUT_FILE", output)
    return work, remote


def export(config: dict, **kwargs) -> int:
    kwargs.setdefault("push", True)
    kwargs.setdefault("allow_new_text", False)
    return exp.commit_and_push(config, json.dumps(config, indent=2) + "\n", reads=3, **kwargs)


def test_sin_cambios_no_crea_commit(repo):
    work, _ = repo
    before = sh(work, "rev-parse", "HEAD")
    assert export(make_config("iddqd")) == exp.EXIT_OK
    assert sh(work, "rev-parse", "HEAD") == before


def test_cambio_se_commitea_y_se_sube(repo):
    work, remote = repo
    assert export(make_config("iddqd", firmware="v18.0.5")) == exp.EXIT_OK
    assert sh(work, "rev-parse", "HEAD") == sh(remote, "rev-parse", "master")
    assert "firmware v18.0.5" in sh(work, "log", "-1", "--format=%s")


def test_texto_nuevo_se_bloquea_y_no_toca_el_fichero(repo):
    work, remote = repo
    original = (work / "UserConfiguration.json").read_text(encoding="utf-8")
    assert export(make_config("iddqd", "mi-password")) == exp.EXIT_NEEDS_CONFIRMATION
    assert (work / "UserConfiguration.json").read_text(encoding="utf-8") == original
    assert sh(work, "status", "--porcelain") == ""
    assert sh(work, "rev-parse", "HEAD") == sh(remote, "rev-parse", "master")


def test_texto_nuevo_con_permiso_explicito_se_publica(repo):
    work, remote = repo
    assert export(make_config("iddqd", "hola"), allow_new_text=True) == exp.EXIT_OK
    assert sh(work, "rev-parse", "HEAD") == sh(remote, "rev-parse", "master")


def test_arbol_sucio_se_rechaza(repo):
    work, _ = repo
    (work / "otro.txt").write_text("x", encoding="utf-8")
    with pytest.raises(exp.ExportError, match="no está limpio"):
        export(make_config("iddqd", firmware="v18.0.5"))


def test_push_fallido_se_reintenta_en_la_siguiente_ejecucion(repo, tmp_path):
    """Regresión del hallazgo de la auditoría: un push fallido dejaba el commit sin subir para siempre."""
    work, remote = repo
    good_url = sh(work, "remote", "get-url", "origin")
    sh(work, "remote", "set-url", "origin", str(tmp_path / "no-existe.git"))
    changed = make_config("iddqd", firmware="v18.0.5")

    with pytest.raises(exp.ExportError, match="el push falló"):
        export(changed)
    assert sh(work, "rev-parse", "HEAD") != sh(remote, "rev-parse", "master")  # commit local, sin subir

    sh(work, "remote", "set-url", "origin", good_url)
    assert export(changed) == exp.EXIT_OK  # misma configuración: ya no hay cambios, pero sí algo que subir
    assert sh(work, "rev-parse", "HEAD") == sh(remote, "rev-parse", "master")


def test_commit_fallido_restaura_el_fichero(repo):
    work, _ = repo
    hook = work / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    original = (work / "UserConfiguration.json").read_text(encoding="utf-8")
    with pytest.raises(exp.ExportError, match="El commit falló"):
        export(make_config("iddqd", firmware="v18.0.5"))
    assert (work / "UserConfiguration.json").read_text(encoding="utf-8") == original
    assert sh(work, "status", "--porcelain") == ""


def test_se_actualiza_desde_el_remoto_antes_de_exportar(repo, tmp_path):
    """Dos máquinas: si el remoto va por delante, se avanza en fast-forward en vez de fallar al subir."""
    work, remote = repo
    other = tmp_path / "otra-maquina"
    subprocess.run(["git", "clone", "-q", "--template=", str(remote), str(other)], check=True, capture_output=True)
    for key, value in (("user.name", "Otra"), ("user.email", "otra@example.invalid")):
        sh(other, "config", key, value)
    (other / "NOTAS.md").write_text("cambio desde la otra máquina\n", encoding="utf-8")
    sh(other, "add", "NOTAS.md")
    sh(other, "commit", "-q", "-m", "nota")
    sh(other, "push", "-q", "origin", "master")

    assert export(make_config("iddqd", firmware="v18.0.5")) == exp.EXIT_OK
    assert (work / "NOTAS.md").exists()
    assert sh(work, "rev-parse", "HEAD") == sh(remote, "rev-parse", "master")


def test_no_push_deja_el_commit_en_local(repo):
    work, remote = repo
    assert export(make_config("iddqd", firmware="v18.0.5"), push=False) == exp.EXIT_OK
    assert sh(work, "rev-parse", "HEAD") != sh(remote, "rev-parse", "master")
