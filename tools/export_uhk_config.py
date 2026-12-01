#!/usr/bin/env python3
"""Exporta la configuración del UHK desde el teclado, la commitea y la sube al remoto.

Flujo:
    1. Prepara (una sola vez, en una caché fuera del repo) un Node portable verificado por
       SHA256 y el código fuente de UHK Agent compilado.
    2. Comprueba que UHK Agent esté cerrado: si está abierto, su sondeo del teclado se mezcla
       con la lectura y devuelve datos corruptos.
    3. Lee la configuración del teclado varias veces hasta obtener lecturas idénticas.
    4. La decodifica a JSON con el código de serialización del propio Agent.
    5. Si cambió respecto a lo publicado: commit (convencional, en español) y push.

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
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("export_uhk_config")

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
OUTPUT_FILE = REPO_ROOT / "UserConfiguration.json"
DECODER_SCRIPT = TOOLS_DIR / "decode_uhk_config.mjs"

AGENT_REPO_URL = "https://github.com/UltimateHackingKeyboard/agent.git"
DEFAULT_AGENT_TAG = "v11.0.0"
# Un tag de git es mutable: se fija también el commit esperado (se amplía al subir de versión).
AGENT_TAG_COMMITS = {"v11.0.0": "02dfe3d3e9c70bd83638d5feb37462a865fbb399"}
NODE_MAJOR = 24
NODE_DIST_URL = f"https://nodejs.org/dist/latest-v{NODE_MAJOR}.x"
DEFAULT_DEVICE = "uhk60v2"

# Paquetes del monorepo de Agent necesarios para leer y decodificar la configuración.
PACKAGES_TO_BUILD = ("uhk-common", "kboot", "mcumgr", "uhk-usb")
PACKAGES_TO_INSTALL = (*PACKAGES_TO_BUILD, "usb")
# Súbelo si cambian PACKAGES_TO_BUILD o el proceso de compilación: invalida la caché antigua.
CACHE_SCHEMA = 2

# Campos que cambian en cada actualización y no contienen datos del usuario.
VOLATILE_KEYS = frozenset({"lastSaveAgentTag", "lastSaveFirmwareTag"})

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


def all_strings(node: Any, ignore_keys: frozenset[str] = VOLATILE_KEYS) -> set[str]:
    """Todos los textos del JSON (valores y claves), salvo los campos volátiles de versión.

    El repositorio es público: cualquier texto libre nuevo (macros de texto, de comando,
    nombres, descripciones...) debe revisarse antes de publicarse.
    """
    if isinstance(node, str):
        return {node}
    found: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            if key not in ignore_keys:
                found |= all_strings(value, ignore_keys)
    elif isinstance(node, list):
        for item in node:
            found |= all_strings(item, ignore_keys)
    return found


def new_strings(published: dict | None, candidate: dict) -> list[str]:
    """Textos presentes en la configuración nueva y ausentes en la ya publicada."""
    return sorted(all_strings(candidate) - all_strings(published))


def positive_int_at_least_two(value: str) -> int:
    number = int(value)
    if number < 2:
        raise argparse.ArgumentTypeError("debe ser >= 2: con menos no hay protección contra lecturas corruptas")
    return number


# --------------------------------------------------------------------------- entorno


def default_cache_dir() -> Path:
    """Caché fuera del repo, configurable con UHK_TOOLS_CACHE (válida en Windows y Linux)."""
    override = os.environ.get("UHK_TOOLS_CACHE")
    if override:
        return Path(override).expanduser()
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


def remove_tree(path: Path) -> None:
    """rmtree que también borra los ficheros de solo lectura de .git (Windows)."""
    def make_writable_and_retry(func: Callable[[str], object], target: str, _error: object) -> None:
        os.chmod(target, stat.S_IWRITE)
        func(target)

    option = {"onexc": make_writable_and_retry} if sys.version_info >= (3, 12) else {"onerror": make_writable_and_retry}
    shutil.rmtree(path, **option)


def download_verified(url: str, destination: Path, expected_sha256: str) -> None:
    """Descarga `url` y solo conserva el fichero si su SHA256 coincide."""
    partial = destination.with_suffix(destination.suffix + ".part")
    digest = hashlib.sha256()
    try:
        with urllib.request.urlopen(url, timeout=60) as response, partial.open("wb") as handle:  # noqa: S310
            while chunk := response.read(1 << 20):
                digest.update(chunk)
                handle.write(chunk)
        if digest.hexdigest() != expected_sha256:
            raise ExportError(f"SHA256 incorrecto al descargar {url}")
        partial.replace(destination)
    finally:
        partial.unlink(missing_ok=True)


def fetch_text(url: str) -> str:
    with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310
        return response.read().decode("utf-8")


def node_executable(node_root: Path) -> Path:
    return node_root / ("node.exe" if platform.system() == "Windows" else "bin/node")


def cached_node(cache_dir: Path) -> Path | None:
    """Node ya instalado y completo (el más reciente), sin necesitar red."""
    candidates = sorted((cache_dir / "node").glob(f"node-v{NODE_MAJOR}.*"), reverse=True)
    for node_root in candidates:
        if (node_root / ".complete").exists() and node_executable(node_root).exists():
            return node_executable(node_root)
    return None


def ensure_node(cache_dir: Path, *, update: bool = False) -> Path:
    """Devuelve un Node portable verificado; solo usa la red si no hay uno o con `update`."""
    existing = cached_node(cache_dir)
    if existing and not update:
        return existing

    suffix = node_platform_suffix(platform.system(), platform.machine())
    file_name, expected_sha = parse_shasums(fetch_text(f"{NODE_DIST_URL}/SHASUMS256.txt"), suffix)
    node_root = cache_dir / "node" / re.sub(r"\.(zip|tar\.xz)$", "", file_name)
    if (node_root / ".complete").exists():
        return node_executable(node_root)

    LOGGER.info("Descargando %s (integridad verificada por SHA256)...", file_name)
    node_parent = node_root.parent
    node_parent.mkdir(parents=True, exist_ok=True)
    if node_root.exists():  # restos de una instalación interrumpida
        remove_tree(node_root)
    with tempfile.TemporaryDirectory(dir=node_parent) as tmp:
        tmp_path = Path(tmp)
        archive = tmp_path / file_name
        download_verified(f"{NODE_DIST_URL}/{file_name}", archive, expected_sha)
        extract_dir = tmp_path / "extracted"
        if file_name.endswith(".zip"):
            with zipfile.ZipFile(archive) as bundle:
                bundle.extractall(extract_dir)
        else:
            if not hasattr(tarfile, "data_filter"):
                raise ExportError("Este Python no soporta extracción segura de tar: actualízalo.")
            with tarfile.open(archive) as bundle:
                bundle.extractall(extract_dir, filter="data")
        extracted_root = extract_dir / node_root.name
        (extracted_root / ".complete").write_text("ok\n", encoding="utf-8")
        extracted_root.rename(node_root)  # atómico: o está completo o no existe
    return node_executable(node_root)


def tool_env(node_exe: Path) -> dict[str, str]:
    """Entorno con el Node portable al principio del PATH (para que npm lo use)."""
    env = os.environ.copy()
    env["PATH"] = str(node_exe.parent) + os.pathsep + env.get("PATH", "")
    return env


def ensure_agent_build(cache_dir: Path, node_exe: Path, agent_tag: str) -> Path:
    """Clona y compila Agent en `agent_tag` (una sola vez). Devuelve la raíz del código."""
    source = cache_dir / "agent-src"
    marker = source / ".built-tag"
    marker_value = f"{agent_tag}|{CACHE_SCHEMA}"
    if marker.exists() and marker.read_text(encoding="utf-8").strip() == marker_value:
        return source

    if source.exists():
        remove_tree(source)
    LOGGER.info("Clonando UHK Agent %s...", agent_tag)
    run(["git", "clone", "--quiet", "--depth", "1", "--branch", agent_tag, AGENT_REPO_URL, str(source)])

    expected_commit = AGENT_TAG_COMMITS.get(agent_tag)
    actual_commit = run(["git", "-C", str(source), "rev-parse", "HEAD"]).stdout.strip()
    if expected_commit and actual_commit != expected_commit:
        remove_tree(source)
        raise ExportError(f"El tag {agent_tag} apunta a {actual_commit[:12]}, no al commit esperado "
                          f"{expected_commit[:12]}: no se compila.")
    if not expected_commit:
        LOGGER.warning("Aviso: no hay commit de referencia para %s (commit %s).", agent_tag, actual_commit[:12])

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

    marker.write_text(marker_value + "\n", encoding="utf-8")
    return source


# --------------------------------------------------------------------------- Agent y teclado


def is_agent_running() -> bool:
    if platform.system() == "Windows":
        # tasklist imprime en la página de códigos de la consola (no UTF-8): se compara en bytes.
        result = subprocess.run(["tasklist", "/FI", "IMAGENAME eq UHK Agent.exe", "/FO", "CSV", "/NH"],
                                capture_output=True, check=True)
        return b"UHK Agent.exe" in result.stdout
    result = subprocess.run(["pgrep", "-x", "-i", "UHK Agent|uhk-agent"], capture_output=True, text=True)
    if result.returncode not in (0, 1):
        raise ExportError(f"No se pudo comprobar si UHK Agent está abierto (pgrep: {result.stderr.strip()})")
    return result.returncode == 0


def close_agent(*, force: bool, wait_seconds: float = 10.0) -> None:
    """Cierra Agent con una petición normal; solo fuerza el cierre si se pide expresamente.

    Un cierre forzado en mitad de una escritura podría dejar la configuración del teclado a medias.
    """
    LOGGER.info("Cerrando UHK Agent%s...", " (forzado)" if force else "")
    if platform.system() == "Windows":
        command = ["taskkill", *(["/F"] if force else []), "/IM", "UHK Agent.exe"]
    else:
        command = ["pkill", "-KILL" if force else "-TERM", "-x", "-i", "UHK Agent|uhk-agent"]
    subprocess.run(command, capture_output=True)
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if not is_agent_running():
            return
        time.sleep(0.5)
    raise ExportError("UHK Agent no se cerró (quizá esté minimizado en la bandeja). Ciérralo desde ahí "
                      "o repite con --force-close.")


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
    if not output.exists():
        raise ExportError("La lectura terminó sin generar datos del teclado.")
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


def has_upstream() -> bool:
    return subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "--abbrev-ref", "@{u}"],
                          capture_output=True).returncode == 0


def published_config() -> dict | None:
    """Configuración ya publicada: la del remoto si hay upstream, si no la de HEAD."""
    refs = ["@{u}", "HEAD"] if has_upstream() else ["HEAD"]
    for ref in refs:
        try:
            return json.loads(git("show", f"{ref}:{OUTPUT_FILE.name}"))
        except (subprocess.CalledProcessError, json.JSONDecodeError):
            continue
    return None


def count_commits(revision_range: str) -> int:
    return int(git("rev-list", "--count", revision_range).strip())


def sync_with_remote() -> None:
    """Trae el remoto y avanza en fast-forward: trabajas en dos máquinas y un push rechazado
    por non-fast-forward es el fallo más probable."""
    if not has_upstream():
        return
    try:
        git("fetch", "--quiet", "origin")
    except subprocess.CalledProcessError:
        LOGGER.warning("Aviso: no se pudo contactar con el remoto (fetch); se trabaja con lo local.")
        return
    if count_commits("HEAD..@{u}") > 0:
        try:
            git("merge", "--ff-only", "@{u}")
        except subprocess.CalledProcessError as error:
            raise ExportError("La rama local y el remoto han divergido: resuélvelo a mano antes de exportar.") from error
        LOGGER.info("Rama local actualizada desde el remoto (fast-forward).")


def push_current_branch() -> None:
    branch = git("branch", "--show-current").strip()
    if not branch:
        raise ExportError("Estás en 'detached HEAD': cambia a una rama antes de hacer push.")
    try:
        git("push", "origin", branch)
    except subprocess.CalledProcessError as error:
        raise ExportError(f"El commit está creado en local, pero el push falló. Reintenta con 'git push origin "
                          f"{branch}' o vuelve a ejecutar este script.\n{(error.stderr or '').strip()[-300:]}") from error
    LOGGER.info("Subido a origin/%s.", branch)


def build_commit_message(config: dict, reads: int) -> str:
    firmware = str(config.get("lastSaveFirmwareTag") or "desconocido").rsplit("/", 1)[-1]
    return (
        f"chore(config): actualiza la configuración del UHK (firmware {firmware})\n\n"
        f"Exportada directamente del teclado con el código de serialización de UHK Agent, tras "
        f"{reads} lecturas consecutivas idénticas (con Agent cerrado, para que su sondeo no "
        f"corrompa la lectura). Formato {config['userConfigMajorVersion']}.{config['userConfigMinorVersion']}."
        f"{config['userConfigPatchVersion']}, {len(config['keymaps'])} keymaps y {len(config['macros'])} macros.\n"
    )


def commit_and_push(config: dict, text: str, reads: int, *, push: bool, allow_new_text: bool) -> int:
    if git("status", "--porcelain").strip():
        raise ExportError("El árbol de git no está limpio. Commitea o descarta los cambios antes de exportar.")

    sync_with_remote()

    fresh = sorted(all_strings(config) - all_strings(published_config()))
    if fresh and not allow_new_text:
        LOGGER.error("Hay textos nuevos en la configuración y el repositorio es PÚBLICO:")
        for item in fresh:
            LOGGER.error("  %r", item)
        LOGGER.error("Revísalos y repite con --allow-new-text si no contienen nada privado.")
        return EXIT_NEEDS_CONFIRMATION

    OUTPUT_FILE.write_text(text, encoding="utf-8", newline="\n")
    git("add", OUTPUT_FILE.name)
    # Se mira lo que realmente queda en el índice: git normaliza los finales de línea al añadir,
    # así que un fichero "modificado" solo por eso no genera commit.
    if git("diff", "--cached", "--name-only", "--", OUTPUT_FILE.name).strip():
        try:
            git("commit", "-F", "-", input_text=build_commit_message(config, reads))
        except subprocess.CalledProcessError as error:
            git("restore", "--staged", "--worktree", "--", OUTPUT_FILE.name)  # no dejar el árbol sucio
            raise ExportError(f"El commit falló (¿hook de pre-commit o identidad de git sin configurar?). "
                              f"El fichero se ha restaurado.\n{(error.stderr or '').strip()[-300:]}") from error
        LOGGER.info("Commit creado: %s", git("log", "--oneline", "-1").strip())
    else:
        git("restore", "--staged", "--worktree", "--", OUTPUT_FILE.name)  # deja el árbol limpio
        LOGGER.info("La configuración no ha cambiado respecto al último commit.")

    if not push:
        LOGGER.info("Sin push (--no-push).")
        return EXIT_OK
    # Un push que falló en una ejecución anterior deja commits sin subir: se reintentan aquí.
    if not has_upstream() or count_commits("@{u}..HEAD") > 0:
        push_current_branch()
    else:
        LOGGER.info("Nada que subir: el remoto ya está al día.")
    return EXIT_OK


# --------------------------------------------------------------------------- CLI


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Exporta la configuración del UHK, la commitea y la sube.")
    parser.add_argument("--device", default=DEFAULT_DEVICE,
                        help="uhk60 | uhk60v2 | uhk80-right | uhk80-left (por defecto: %(default)s)")
    parser.add_argument("--agent-tag", default=DEFAULT_AGENT_TAG,
                        help="Versión de Agent cuyo código decodifica (por defecto: %(default)s)")
    parser.add_argument("--reads", type=positive_int_at_least_two, default=3,
                        help="Lecturas idénticas consecutivas exigidas (mínimo 2)")
    parser.add_argument("--max-attempts", type=int, default=10, help="Máximo de lecturas antes de rendirse")
    parser.add_argument("--close-agent", action="store_true", help="Cierra UHK Agent (petición normal) si está abierto")
    parser.add_argument("--force-close", action="store_true", help="Fuerza el cierre de Agent (último recurso)")
    parser.add_argument("--update-node", action="store_true", help="Busca y descarga un Node 24 más reciente")
    parser.add_argument("--no-push", action="store_true", help="Commitea pero no hace push")
    parser.add_argument("--dry-run", action="store_true", help="No toca el repo; deja el JSON en la caché")
    parser.add_argument("--allow-new-text", action="store_true",
                        help="Permite publicar textos nuevos (revísalos antes: el repo es público)")
    parser.add_argument("--cache-dir", type=Path, default=default_cache_dir(), help="Caché de herramientas")
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser.parse_args(argv)


def run_export(args: argparse.Namespace) -> int:
    args.cache_dir.mkdir(parents=True, exist_ok=True)
    node_exe = ensure_node(args.cache_dir, update=args.update_node)
    source = ensure_agent_build(args.cache_dir, node_exe, args.agent_tag)

    if is_agent_running():
        if not (args.close_agent or args.force_close):
            raise ExportError("UHK Agent está abierto y corrompería la lectura. Ciérralo o usa --close-agent.")
        close_agent(force=args.force_close)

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
    return commit_and_push(config, text, reads, push=not args.no_push, allow_new_text=args.allow_new_text)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # evita mojibake en consolas de Windows
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(message)s")
    try:
        return run_export(args)
    except ExportError as error:
        LOGGER.error("ERROR: %s", error)
    except subprocess.CalledProcessError as error:
        LOGGER.error("ERROR al ejecutar %s:\n%s", error.cmd, (error.stderr or error.stdout or "").strip()[-600:])
    except OSError as error:  # red caída, git/npm no instalado, disco...
        LOGGER.error("ERROR del sistema o de red: %s", error)
    except (ValueError, KeyError) as error:  # JSON inesperado del decodificador
        LOGGER.error("ERROR: datos inesperados al procesar la configuración (%s: %s)", type(error).__name__, error)
    return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
