#!/usr/bin/env python3
"""Exporta la configuración del UHK desde el teclado, la commitea y la sube al remoto.

Flujo:
    1. Prepara (una sola vez, en una caché fuera del repo) un Node portable verificado por
       SHA256 y el código fuente de UHK Agent compilado.
    2. Comprueba que UHK Agent esté cerrado: si está abierto, su sondeo del teclado se mezcla
       con la lectura y devuelve datos corruptos.
    3. Lee la configuración del teclado varias veces hasta obtener lecturas idénticas.
    4. La decodifica a JSON con el código de serialización del propio Agent.
    5. Si cambió respecto al último commit: commit (convencional, en español) y push.

Solo LEE del teclado: nunca escribe en él.

Uso:
    python tools/export_uhk_config.py              # exporta, commitea y hace push
    python tools/export_uhk_config.py --no-push    # exporta y commitea, sin push
    python tools/export_uhk_config.py --dry-run    # no toca el repo: deja el JSON en la caché
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from collections.abc import Callable
from pathlib import Path

LOGGER = logging.getLogger("export_uhk_config")

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
OUTPUT_FILE = REPO_ROOT / "UserConfiguration.json"
DECODER_SCRIPT = TOOLS_DIR / "decode_uhk_config.mjs"

AGENT_REPO_URL = "https://github.com/UltimateHackingKeyboard/agent.git"
DEFAULT_AGENT_TAG = "v11.0.0"
NODE_MAJOR = 24
NODE_DIST_URL = f"https://nodejs.org/dist/latest-v{NODE_MAJOR}.x"
DEFAULT_DEVICE = "uhk60v2"

# Paquetes del monorepo de Agent necesarios para leer y decodificar la configuración.
PACKAGES_TO_BUILD = ("uhk-common", "kboot", "mcumgr", "uhk-usb")
PACKAGES_TO_INSTALL = (*PACKAGES_TO_BUILD, "usb")

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_NEEDS_CONFIRMATION = 3


class ExportError(Exception):
    """Error esperado y explicable al usuario (no un fallo de programación)."""


# --------------------------------------------------------------------------- utilidades puras


def parse_shasums(shasums_text: str, platform_suffix: str) -> tuple[str, str]:
    """Devuelve (nombre_fichero, sha256) del Node para la plataforma dada."""
    pattern = re.compile(rf"^node-v\d+\.\d+\.\d+-{re.escape(platform_suffix)}$")
    for line in shasums_text.splitlines():
        parts = line.split()
        if len(parts) == 2 and pattern.match(parts[1]):
            return parts[1], parts[0]
    raise ExportError(f"No hay Node {NODE_MAJOR} para '{platform_suffix}' en SHASUMS256.txt")


def node_platform_suffix(system: str, machine: str) -> str:
    """Sufijo del fichero de Node para el sistema y la arquitectura."""
    machine = machine.lower()
    if system == "Windows" and machine in {"amd64", "x86_64"}:
        return "win-x64.zip"
    if system == "Linux" and machine in {"x86_64", "amd64"}:
        return "linux-x64.tar.xz"
    if system == "Linux" and machine in {"aarch64", "arm64"}:
        return "linux-arm64.tar.xz"
    raise ExportError(f"Plataforma no soportada: {system}/{machine}")


def find_stable_read(read_once: Callable[[], bytes], required: int, max_attempts: int) -> tuple[bytes, int]:
    """Lee hasta obtener `required` lecturas consecutivas idénticas.

    Devuelve (datos, número_de_lecturas_hechas). Si el enlace USB es inestable y nunca se
    estabiliza, falla en vez de devolver datos dudosos.
    """
    previous_digest = ""
    streak = 0
    for attempt in range(1, max_attempts + 1):
        data = read_once()
        digest = hashlib.sha256(data).hexdigest()
        streak = streak + 1 if digest == previous_digest else 1
        previous_digest = digest
        LOGGER.info("  lectura %d: %d bytes, sha256 %s..., racha %d/%d", attempt, len(data), digest[:12], streak, required)
        if streak >= required:
            return data, attempt
    raise ExportError(
        f"Las lecturas no se estabilizaron tras {max_attempts} intentos. Prueba con otro cable "
        "o conectando el teclado directamente a un puerto trasero, sin hubs."
    )


def macro_texts(config: dict | None) -> set[str]:
    """Todos los textos que escriben las macros (el repo es público: conviene revisarlos)."""
    texts: set[str] = set()
    for macro in (config or {}).get("macros", []):
        for action in macro.get("macroActions", []):
            if isinstance(action.get("text"), str):
                texts.add(action["text"])
    return texts


def new_macro_texts(old_config: dict | None, new_config: dict) -> list[str]:
    """Textos de macros presentes en la configuración nueva y ausentes en la anterior."""
    return sorted(macro_texts(new_config) - macro_texts(old_config))


# --------------------------------------------------------------------------- entorno


def default_cache_dir() -> Path:
    """Caché fuera del repo, configurable con UHK_TOOLS_CACHE (válida en Windows y Linux)."""
    override = os.environ.get("UHK_TOOLS_CACHE")
    if override:
        return Path(override)
    if platform.system() == "Windows":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return base / "uhk-config-tools"


def run(command: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None,
        input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    """Ejecuta un comando (siempre como lista, sin shell) y falla si devuelve error."""
    LOGGER.debug("$ %s", " ".join(command))
    return subprocess.run(command, cwd=cwd, env=env, input=input_text, check=True,
                          capture_output=True, text=True, encoding="utf-8", errors="replace")


def download_verified(url: str, destination: Path, expected_sha256: str) -> None:
    """Descarga `url` y solo conserva el fichero si su SHA256 coincide."""
    partial = destination.with_suffix(destination.suffix + ".part")
    digest = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=60) as response, partial.open("wb") as handle:  # noqa: S310
        while chunk := response.read(1 << 20):
            digest.update(chunk)
            handle.write(chunk)
    if digest.hexdigest() != expected_sha256:
        partial.unlink(missing_ok=True)
        raise ExportError(f"SHA256 incorrecto al descargar {url}")
    partial.replace(destination)


def fetch_text(url: str) -> str:
    with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310
        return response.read().decode("utf-8")


def ensure_node(cache_dir: Path) -> Path:
    """Instala (si falta) un Node portable verificado y devuelve la ruta a su ejecutable."""
    suffix = node_platform_suffix(platform.system(), platform.machine())
    file_name, expected_sha = parse_shasums(fetch_text(f"{NODE_DIST_URL}/SHASUMS256.txt"), suffix)
    node_root = cache_dir / "node" / re.sub(r"\.(zip|tar\.xz)$", "", file_name)
    node_exe = node_root / ("node.exe" if platform.system() == "Windows" else "bin/node")
    if node_exe.exists():
        return node_exe

    LOGGER.info("Descargando %s (verificado por SHA256)...", file_name)
    node_root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_dir) as tmp:
        archive = Path(tmp) / file_name
        download_verified(f"{NODE_DIST_URL}/{file_name}", archive, expected_sha)
        if file_name.endswith(".zip"):
            with zipfile.ZipFile(archive) as bundle:
                bundle.extractall(node_root.parent)
        else:
            with tarfile.open(archive) as bundle:
                bundle.extractall(node_root.parent, filter="data")
    if not node_exe.exists():
        raise ExportError(f"Node descargado pero no encontrado en {node_exe}")
    return node_exe


def tool_env(node_exe: Path) -> dict[str, str]:
    """Entorno con el Node portable al principio del PATH (para que npm lo use)."""
    env = os.environ.copy()
    env["PATH"] = str(node_exe.parent) + os.pathsep + env.get("PATH", "")
    return env


def ensure_agent_build(cache_dir: Path, node_exe: Path, agent_tag: str) -> Path:
    """Clona y compila Agent en `agent_tag` (una sola vez). Devuelve la raíz del código."""
    source = cache_dir / "agent-src"
    marker = source / ".built-tag"
    if marker.exists() and marker.read_text(encoding="utf-8").strip() == agent_tag:
        return source

    if source.exists():
        shutil.rmtree(source)
    LOGGER.info("Clonando UHK Agent %s...", agent_tag)
    run(["git", "clone", "--quiet", "--depth", "1", "--branch", agent_tag, AGENT_REPO_URL, str(source)])

    npm = str(node_exe.parent / ("npm.cmd" if platform.system() == "Windows" else "npm"))
    env = tool_env(node_exe)
    # --ignore-scripts: ningún paquete descargado ejecuta código durante la instalación.
    install = [npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund", "--loglevel=error"]
    LOGGER.info("Instalando dependencias...")
    run(install, cwd=source, env=env)
    for package in PACKAGES_TO_INSTALL:
        run(install, cwd=source / "packages" / package, env=env)
    LOGGER.info("Compilando paquetes de Agent...")
    for package in PACKAGES_TO_BUILD:
        run([npm, "run", "build"], cwd=source / "packages" / package, env=env)

    marker.write_text(agent_tag + "\n", encoding="utf-8")
    return source


# --------------------------------------------------------------------------- Agent y teclado


def is_agent_running() -> bool:
    if platform.system() == "Windows":
        # tasklist imprime en la página de códigos de la consola (no UTF-8): se compara en bytes.
        result = subprocess.run(["tasklist", "/FI", "IMAGENAME eq UHK Agent.exe", "/FO", "CSV", "/NH"],
                                capture_output=True, check=True)
        return b"UHK Agent.exe" in result.stdout
    result = subprocess.run(["pgrep", "-x", "-i", "UHK Agent|uhk-agent"], capture_output=True, text=True)
    return result.returncode == 0


def close_agent() -> None:
    LOGGER.info("Cerrando UHK Agent...")
    if platform.system() == "Windows":
        subprocess.run(["taskkill", "/F", "/IM", "UHK Agent.exe"], capture_output=True, text=True)
    else:
        subprocess.run(["pkill", "-x", "-i", "UHK Agent|uhk-agent"], capture_output=True, text=True)


def read_config_once(node_exe: Path, source: Path, device: str, workdir: Path) -> bytes:
    """Una lectura de la configuración validada del teclado (solo lectura)."""
    loader = (source / "node_modules" / "tsx" / "dist" / "loader.mjs").as_uri()
    env = tool_env(node_exe)
    env["TSX_TSCONFIG_PATH"] = str(source / "packages" / "usb" / "tsconfig.json")
    output = workdir / "user-config.read"
    output.unlink(missing_ok=True)
    try:
        run([str(node_exe), "--import", loader, str(source / "packages" / "usb" / "read-config.ts"),
             "--device", device], cwd=workdir, env=env)
    except subprocess.CalledProcessError as error:
        raise ExportError(
            f"No se pudo leer el teclado ('{device}'). ¿Está conectado y UHK Agent cerrado?\n"
            f"{(error.stderr or error.stdout or '').strip()[-400:]}"
        ) from error
    return output.read_bytes()


def decode_config(node_exe: Path, source: Path, binary: bytes, workdir: Path) -> tuple[dict, str]:
    """Decodifica el binario a JSON con el código del Agent. Devuelve (config, texto_json)."""
    binary_path = workdir / "stable-config.bin"
    json_path = workdir / "UserConfiguration.json"
    binary_path.write_bytes(binary)
    dist_index = source / "packages" / "uhk-common" / "dist" / "index.js"
    try:
        result = run([str(node_exe), str(DECODER_SCRIPT), str(dist_index), str(binary_path), str(json_path)])
    except subprocess.CalledProcessError as error:
        raise ExportError(f"La configuración leída no se pudo decodificar:\n{error.stderr.strip()[-400:]}") from error
    summary = json.loads(result.stdout.strip().splitlines()[-1])
    LOGGER.info("Decodificada: formato %s, %d keymaps, %d macros", summary["version"], summary["keymaps"],
                summary["macros"])
    text = json_path.read_text(encoding="utf-8")
    return json.loads(text), text


# --------------------------------------------------------------------------- git


def git(*args: str, input_text: str | None = None) -> str:
    return run(["git", "-C", str(REPO_ROOT), *args], input_text=input_text).stdout


def committed_config() -> dict | None:
    try:
        return json.loads(git("show", f"HEAD:{OUTPUT_FILE.name}"))
    except subprocess.CalledProcessError:
        return None


def build_commit_message(config: dict, reads: int) -> str:
    firmware = str(config.get("lastSaveFirmwareTag") or "desconocido").rsplit("/", 1)[-1]
    return (
        f"chore(config): actualiza la configuración del UHK (firmware {firmware})\n\n"
        f"Exportada directamente del teclado con el código de serialización de UHK Agent, tras "
        f"{reads} lecturas consecutivas idénticas (con Agent cerrado, para que su sondeo no "
        f"corrompa la lectura). Formato {config['userConfigMajorVersion']}.{config['userConfigMinorVersion']}."
        f"{config['userConfigPatchVersion']}, {len(config['keymaps'])} keymaps y {len(config['macros'])} macros.\n"
    )


def commit_and_push(config: dict, text: str, reads: int, *, push: bool, allow_new_macro_text: bool) -> int:
    if git("status", "--porcelain").strip():
        raise ExportError("El árbol de git no está limpio. Commitea o descarta los cambios antes de exportar.")

    new_texts = new_macro_texts(committed_config(), config)
    if new_texts and not allow_new_macro_text:
        LOGGER.error("Hay textos de macros nuevos y el repositorio es PÚBLICO:")
        for item in new_texts:
            LOGGER.error("  %r", item)
        LOGGER.error("Revísalos y repite con --allow-new-macro-text si no contienen nada privado.")
        return EXIT_NEEDS_CONFIRMATION

    OUTPUT_FILE.write_text(text, encoding="utf-8", newline="\n")
    if not git("status", "--porcelain", "--", OUTPUT_FILE.name).strip():
        LOGGER.info("Sin cambios respecto al último commit: nada que subir.")
        return EXIT_OK

    git("add", OUTPUT_FILE.name)
    git("commit", "-F", "-", input_text=build_commit_message(config, reads))
    LOGGER.info("Commit creado: %s", git("log", "--oneline", "-1").strip())
    if push:
        branch = git("branch", "--show-current").strip()
        git("push", "origin", branch)
        LOGGER.info("Subido a origin/%s.", branch)
    else:
        LOGGER.info("Sin push (--no-push).")
    return EXIT_OK


# --------------------------------------------------------------------------- CLI


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Exporta la configuración del UHK, la commitea y la sube.")
    parser.add_argument("--device", default=DEFAULT_DEVICE,
                        help="uhk60 | uhk60v2 | uhk80-right | uhk80-left (por defecto: %(default)s)")
    parser.add_argument("--agent-tag", default=DEFAULT_AGENT_TAG,
                        help="Versión de Agent cuyo código decodifica (por defecto: %(default)s)")
    parser.add_argument("--reads", type=int, default=3, help="Lecturas idénticas consecutivas exigidas")
    parser.add_argument("--max-attempts", type=int, default=10, help="Máximo de lecturas antes de rendirse")
    parser.add_argument("--close-agent", action="store_true", help="Cierra UHK Agent si está abierto")
    parser.add_argument("--no-push", action="store_true", help="Commitea pero no hace push")
    parser.add_argument("--dry-run", action="store_true", help="No toca el repo; deja el JSON en la caché")
    parser.add_argument("--allow-new-macro-text", action="store_true",
                        help="Permite subir textos de macros nuevos (revísalos antes: el repo es público)")
    parser.add_argument("--cache-dir", type=Path, default=default_cache_dir(), help="Caché de herramientas")
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # evita mojibake en consolas de Windows
        stream.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(message)s")
    try:
        args.cache_dir.mkdir(parents=True, exist_ok=True)
        node_exe = ensure_node(args.cache_dir)
        source = ensure_agent_build(args.cache_dir, node_exe, args.agent_tag)

        if is_agent_running():
            if not args.close_agent:
                raise ExportError("UHK Agent está abierto y corrompería la lectura. Ciérralo o usa --close-agent.")
            close_agent()

        LOGGER.info("Leyendo el teclado (solo lectura)...")
        with tempfile.TemporaryDirectory(dir=args.cache_dir) as tmp:
            workdir = Path(tmp)
            binary, reads = find_stable_read(
                lambda: read_config_once(node_exe, source, args.device, workdir), args.reads, args.max_attempts)
            config, text = decode_config(node_exe, source, binary, workdir)

        if args.dry_run:
            preview = args.cache_dir / "last-export.json"
            preview.write_text(text, encoding="utf-8", newline="\n")
            LOGGER.info("Dry-run: JSON en %s (el repo no se ha tocado).", preview)
            return EXIT_OK
        return commit_and_push(config, text, reads, push=not args.no_push,
                               allow_new_macro_text=args.allow_new_macro_text)
    except ExportError as error:
        LOGGER.error("ERROR: %s", error)
        return EXIT_ERROR
    except subprocess.CalledProcessError as error:
        LOGGER.error("ERROR al ejecutar %s:\n%s", error.cmd, (error.stderr or error.stdout or "").strip()[-600:])
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
