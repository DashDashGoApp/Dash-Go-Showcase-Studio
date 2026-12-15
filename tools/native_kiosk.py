#!/usr/bin/env python3
"""Dash-Go 2.0.0 native client (dashgo-kiosk) contract for Dash-Go Showcase Studio.

Studio's user-facing session is a private browser window. Dash-Go 2.0.0 adds a
second, first-class client: the Rust X11 kiosk built from `app/kiosk`. Plan rule
S1 refuses a stable candidate that never exercises that native client, so this
module owns the four things Studio must be able to do with it:

* recognise a candidate that carries the kiosk crate (and demand the kiosk from
  every >= 2.0.0 candidate, so a 2.0.0 handoff without it fails closed);
* verify the staged crate, its pinned Rust toolchain, and the paint-table data
  (`kiosk-data`) the launcher requires before the kiosk can present anything;
* stage that runtime data into the packaged application root;
* prove the client on a headless Linux lane. `dashgo-kiosk shots` runs the real
  frame loop and scene builder with no DISPLAY and no X server, and
  `dashgo-kiosk data-probe` reads the live Showcase server's dashboard sources.
  Both are the client's own commands, not a Studio reimplementation.

Nothing here launches an X11 session: a build lane has no display, and the kiosk
must be provably usable on one.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

CRATE_DIRECTORY = "kiosk"
CRATE_SOURCE_PARTS = ("kiosk", "Cargo.toml")
NATIVE_CLIENT_MINIMUM_VERSION = (2, 0, 0)
RUNTIME_DATA_DIRECTORY = "kiosk-data"
BINARY_PATTERN = re.compile(r"^dashgo-kiosk-linux-(?:amd64|386|arm64|armv7|armv6)$")
TOOLCHAIN_CHANNEL = re.compile(r"^\d+\.\d+\.\d+$")
ELF_MACHINES = {3: "i386", 40: "arm", 62: "x86_64", 183: "aarch64"}
ELF_MACHINE_BY_SUFFIX = {"amd64": "x86_64", "386": "i386", "arm64": "aarch64", "armv7": "arm", "armv6": "arm"}
PROOF_SCHEMA = 1
PROOF_PURPOSE = "dash-go native client proof"


class NativeKioskError(RuntimeError):
    """Raised when a candidate's native client contract is unsatisfied."""


# --------------------------------------------------------------------------- #
# Version and policy
# --------------------------------------------------------------------------- #
def numeric_version(value: object) -> tuple[int, int, int] | None:
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)(?:-[0-9A-Za-z.\-]+)?$", str(value or "").strip())
    if match is None:
        return None
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def native_client_required(dashgo_version: object) -> bool:
    """True when this Dash-Go line ships the native kiosk client."""
    parsed = numeric_version(dashgo_version)
    if parsed is None:
        raise NativeKioskError(f"Dash-Go version {dashgo_version!r} is not a release version")
    return parsed >= NATIVE_CLIENT_MINIMUM_VERSION


def _require_string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise NativeKioskError(f"studio.manifest.json nativeClient.{label} must be a non-empty string")
    return value.strip()


def load_policy(manifest: object) -> dict:
    """Return the normalized `nativeClient` build/proof policy from the manifest."""
    if not isinstance(manifest, dict):
        raise NativeKioskError("studio.manifest.json must be a JSON object")
    block = manifest.get("nativeClient")
    if not isinstance(block, dict):
        raise NativeKioskError("studio.manifest.json is missing the nativeClient build policy")
    policy: dict[str, Any] = {
        "cratePath": _require_string(block.get("cratePath"), "cratePath"),
        "rustToolchain": _require_string(block.get("rustToolchain"), "rustToolchain"),
        "cargoTarget": _require_string(block.get("cargoTarget"), "cargoTarget"),
        "binaryName": _require_string(block.get("binaryName"), "binaryName"),
        "runtimeDataPath": _require_string(block.get("runtimeDataPath"), "runtimeDataPath"),
    }
    if policy["cratePath"] != "app/kiosk":
        raise NativeKioskError("nativeClient.cratePath must be app/kiosk")
    if not TOOLCHAIN_CHANNEL.fullmatch(policy["rustToolchain"]):
        raise NativeKioskError("nativeClient.rustToolchain must be an exact X.Y.Z Rust channel")
    if not policy["cargoTarget"].endswith("-unknown-linux-musl"):
        raise NativeKioskError("nativeClient.cargoTarget must be a static musl Linux target")
    if not BINARY_PATTERN.fullmatch(policy["binaryName"]):
        raise NativeKioskError("nativeClient.binaryName must be dashgo-kiosk-linux-<arch>")
    if policy["runtimeDataPath"] != RUNTIME_DATA_DIRECTORY:
        raise NativeKioskError(f"nativeClient.runtimeDataPath must be {RUNTIME_DATA_DIRECTORY}")

    proof = block.get("proof")
    if not isinstance(proof, dict):
        raise NativeKioskError("studio.manifest.json nativeClient.proof must be an object")
    if proof.get("mode") != "offscreen-shots":
        raise NativeKioskError("nativeClient.proof.mode must be offscreen-shots")
    viewport = _require_string(proof.get("viewport"), "proof.viewport")
    match = re.fullmatch(r"(\d{2,5})x(\d{2,5})", viewport)
    if match is None:
        raise NativeKioskError("nativeClient.proof.viewport must be WIDTHxHEIGHT")
    seconds = proof.get("seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds <= 0:
        raise NativeKioskError("nativeClient.proof.seconds must be a positive number")
    for key in ("minimumFrames", "minimumSceneItems", "minimumPngBytes"):
        value = proof.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise NativeKioskError(f"nativeClient.proof.{key} must be a positive integer")
    policy["proof"] = {
        "mode": "offscreen-shots",
        "viewport": viewport,
        "seconds": float(seconds),
        "minimumFrames": int(proof["minimumFrames"]),
        "minimumSceneItems": int(proof["minimumSceneItems"]),
        "minimumPngBytes": int(proof["minimumPngBytes"]),
    }
    return policy


def crate_present(app: Path) -> bool:
    crate = app / CRATE_DIRECTORY
    return all((crate / name).is_file() for name in ("Cargo.toml", "rust-toolchain.toml"))


# --------------------------------------------------------------------------- #
# Staged source verification
# --------------------------------------------------------------------------- #
_STYLE_TABLE_NAME = re.compile(r"^styles_(\d+x\d+)(?:_[A-Za-z0-9]+)?\.json$")


def style_table_size(table: Path) -> str:
    """Return the WxH size a styles_<W>x<H>[_variant].json paint table belongs to.

    Dash-Go ships variant tables such as styles_1920x1080_lite.json as test/capture
    fixtures; they share the base size's theme slots (slots_1920x1080.json). Only
    the base table has its own slots file.
    """
    match = _STYLE_TABLE_NAME.match(table.name)
    if match is None:
        raise NativeKioskError(f"unrecognized paint table name: {table.name}")
    return match.group(1)


def _cargo_value(text: str, key: str) -> str:
    match = re.search(rf"^{re.escape(key)}\s*=\s*\"([^\"]*)\"", text, re.MULTILINE)
    return match.group(1) if match else ""


def verify_staged_client(app: Path, policy: dict) -> dict:
    """Verify the staged kiosk crate, toolchain, and paint-table data fail closed."""
    crate = app / CRATE_DIRECTORY
    for relative in ("Cargo.toml", "Cargo.lock", "rust-toolchain.toml", "src/main.rs"):
        if not (crate / relative).is_file():
            raise NativeKioskError(f"native client crate is missing {relative}: app/kiosk/{relative}")

    cargo = (crate / "Cargo.toml").read_text(encoding="utf-8")
    package = _cargo_value(cargo, "name")
    if package != "dashgo-kiosk":
        raise NativeKioskError(f"app/kiosk/Cargo.toml declares package {package!r}; expected dashgo-kiosk")

    toolchain = (crate / "rust-toolchain.toml").read_text(encoding="utf-8")
    channel = _cargo_value(toolchain, "channel")
    if channel != policy["rustToolchain"]:
        raise NativeKioskError(
            f"app/kiosk/rust-toolchain.toml pins Rust {channel or '<none>'}; "
            f"Studio pins {policy['rustToolchain']}"
        )
    if policy["cargoTarget"] not in toolchain:
        raise NativeKioskError(
            f"app/kiosk/rust-toolchain.toml does not declare the pinned target {policy['cargoTarget']}"
        )

    main = (crate / "src" / "main.rs").read_text(encoding="utf-8")
    for token, why in (
        ("\n        Some(\"shots\")", "the offscreen `shots` command"),
        ("Some(\"data-probe\")", "the `data-probe` client probe"),
        ("--scene-name", "the native status pages"),
    ):
        if token not in main and token.lstrip("\n ") not in main:
            raise NativeKioskError(f"app/kiosk/src/main.rs no longer exposes {why}; the Studio native proof cannot run")

    styles = sorted((crate / "fixtures" / "visual").glob("styles_*x*.json"))
    if not styles:
        raise NativeKioskError("app/kiosk/fixtures/visual has no styles_<W>x<H>.json paint table")
    themes = crate / "fixtures" / "themes"
    if not (themes / "basic_palette.json").is_file():
        raise NativeKioskError("app/kiosk/fixtures/themes/basic_palette.json (theme fixtures) is missing")
    for table in styles:
        size = style_table_size(table)
        if not (themes / f"slots_{size}.json").is_file():
            raise NativeKioskError(f"app/kiosk/fixtures/themes/slots_{size}.json is missing for {table.name}")

    launcher = app / "kiosk.sh"
    if not launcher.is_file():
        raise NativeKioskError("app/kiosk.sh (the dual-runtime launcher) is missing")
    launcher_text = launcher.read_text(encoding="utf-8")
    for token in ("dashgo-kiosk", "kiosk-data", "DASHGO_KIOSK_FIXTURES"):
        if token not in launcher_text:
            raise NativeKioskError(f"app/kiosk.sh no longer references {token!r}; the native client is not selectable")

    return {
        "package": package,
        "rustToolchain": channel,
        "cargoTarget": policy["cargoTarget"],
        "binaryName": policy["binaryName"],
        "styleTables": [table.name for table in styles],
        "themeFiles": ["basic_palette.json"] + sorted(row.name for row in themes.glob("slots_*x*.json")),
    }


# --------------------------------------------------------------------------- #
# Runtime data staging
# --------------------------------------------------------------------------- #
def stage_runtime_data(app: Path, destination: Path) -> dict:
    """Copy the paint tables and theme fixtures into the packaged `kiosk-data` root."""
    crate = app / CRATE_DIRECTORY
    visual_source = crate / "fixtures" / "visual"
    theme_source = crate / "fixtures" / "themes"
    if not visual_source.is_dir() or not theme_source.is_dir():
        raise NativeKioskError("the staged kiosk crate has no fixtures/visual or fixtures/themes tree")

    visual_target = destination / "visual"
    theme_target = destination / "themes"
    for target in (visual_target, theme_target):
        if target.exists():
            shutil.rmtree(target)
        target.mkdir(parents=True, exist_ok=True)

    styles = sorted(visual_source.glob("styles_*x*.json"))
    for table in styles:
        shutil.copy2(table, visual_target / table.name)
    kept_themes = []
    palette = theme_source / "basic_palette.json"
    if not palette.is_file():
        raise NativeKioskError("app/kiosk/fixtures/themes/basic_palette.json is missing")
    shutil.copy2(palette, theme_target / palette.name)
    kept_themes.append(palette.name)
    sizes: list[str] = []
    for table in styles:
        size = style_table_size(table)
        if size not in sizes:
            sizes.append(size)
    for size in sizes:
        slots = theme_source / f"slots_{size}.json"
        if not slots.is_file():
            raise NativeKioskError(f"app/kiosk/fixtures/themes/slots_{size}.json is missing")
        shutil.copy2(slots, theme_target / slots.name)
        kept_themes.append(slots.name)

    return {
        "path": destination.name,
        "styleTables": [table.name for table in styles],
        "themeFiles": sorted(kept_themes),
        "fileCount": len(styles) + len(kept_themes),
        "sha256": tree_digest(destination),
    }


def tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted((row for row in root.rglob("*") if row.is_file()), key=lambda row: row.as_posix()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(bytes.fromhex(file_sha256(path)))
    return digest.hexdigest()


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


# --------------------------------------------------------------------------- #
# Binary inspection
# --------------------------------------------------------------------------- #
def elf_details(path: Path) -> dict:
    """Return the ELF class/machine/type and whether the image needs an interpreter."""
    data = path.read_bytes()
    if len(data) < 64 or data[:4] != b"\x7fELF":
        raise NativeKioskError(f"{path.name} is not an ELF image")
    is_64 = data[4] == 2
    endian = "<" if data[5] == 1 else ">"
    if is_64:
        e_type, e_machine = struct.unpack_from(endian + "HH", data, 16)
        e_phoff = struct.unpack_from(endian + "Q", data, 32)[0]
        e_phentsize, e_phnum = struct.unpack_from(endian + "HH", data, 54)
    else:
        e_type, e_machine = struct.unpack_from(endian + "HH", data, 16)
        e_phoff = struct.unpack_from(endian + "I", data, 28)[0]
        e_phentsize, e_phnum = struct.unpack_from(endian + "HH", data, 42)
    if e_phoff <= 0 or e_phnum <= 0:
        raise NativeKioskError(f"{path.name} has no ELF program headers")
    interpreter = False
    for index in range(e_phnum):
        offset = e_phoff + index * e_phentsize
        if offset + 4 > len(data):
            raise NativeKioskError(f"{path.name} has a truncated ELF program header table")
        (p_type,) = struct.unpack_from(endian + "I", data, offset)
        if p_type == 3:  # PT_INTERP
            interpreter = True
    return {
        "class": 64 if is_64 else 32,
        "type": "static-pie" if e_type == 3 else ("executable" if e_type == 2 else f"0x{e_type:x}"),
        "machine": ELF_MACHINES.get(e_machine, f"0x{e_machine:x}"),
        "interpreter": interpreter,
        "stripped": b".symtab\x00" not in data,
        "sizeBytes": len(data),
    }


def verify_binary_identity(binary: Path, policy: dict) -> dict:
    details = elf_details(binary)
    suffix = policy["binaryName"].rsplit("-", 1)[1]
    expected = ELF_MACHINE_BY_SUFFIX.get(suffix)
    if expected is not None and details["machine"] != expected:
        raise NativeKioskError(
            f"{binary.name} targets ELF machine {details['machine']}; the packaged lane is {expected}"
        )
    if details["interpreter"]:
        raise NativeKioskError(f"{binary.name} still needs a dynamic loader; a static musl client is required")
    return {"binaryName": binary.name, "sha256": file_sha256(binary), "elf": details}


# --------------------------------------------------------------------------- #
# Toolchain and build
# --------------------------------------------------------------------------- #
def rust_toolchain_report(cargo: str = "cargo") -> dict:
    """Return the cargo/rustc versions the lane will build with."""
    report = {}
    for tool in (cargo, "rustc"):
        try:
            output = subprocess.run([tool, "--version"], capture_output=True, text=True, timeout=120, check=False)
        except FileNotFoundError as exc:
            raise NativeKioskError(f"the native client lane needs {tool} on PATH: {exc}") from exc
        if output.returncode != 0:
            raise NativeKioskError(f"{tool} --version failed: {output.stderr.strip() or output.stdout.strip()}")
        report[tool] = output.stdout.strip()
    return report


def assert_pinned_toolchain(report: dict, policy: dict) -> None:
    for tool, line in report.items():
        match = re.search(r"(\d+\.\d+\.\d+)", line)
        if match is None:
            raise NativeKioskError(f"cannot read a Rust version from {tool}: {line!r}")
        if match.group(1) != policy["rustToolchain"]:
            raise NativeKioskError(
                f"{tool} is {match.group(1)}; the candidate pins Rust {policy['rustToolchain']}"
            )


def build_client(
    app: Path,
    policy: dict,
    *,
    cargo: str,
    target_dir: Path,
    log_path: Path,
    env: dict[str, str] | None = None,
    timeout: int = 3600,
) -> Path:
    """Build the static musl kiosk and return the produced binary path."""
    command = [
        cargo,
        "build",
        "--release",
        "--locked",
        "--target",
        policy["cargoTarget"],
        "--manifest-path",
        str(app / "kiosk" / "Cargo.toml"),
    ]
    build_env = {**os.environ, "CARGO_TARGET_DIR": str(target_dir), "CARGO_TERM_COLOR": "never"}
    if env:
        build_env.update(env)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    with log_path.open("w", encoding="utf-8") as log:
        log.write("$ " + " ".join(command) + "\n")
        log.flush()
        completed = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, env=build_env, timeout=timeout, check=False)
    if completed.returncode != 0:
        tail = log_path.read_text(encoding="utf-8", errors="replace")[-4000:]
        raise NativeKioskError(
            f"dashgo-kiosk build failed (exit {completed.returncode}) after {time.monotonic() - started:.0f}s:\n{tail}"
        )
    binary = target_dir / policy["cargoTarget"] / "release" / "dashgo-kiosk"
    if not binary.is_file():
        raise NativeKioskError(f"the kiosk build reported success but produced no {binary.name} binary")
    return binary


# --------------------------------------------------------------------------- #
# Headless proof
# --------------------------------------------------------------------------- #
def parse_shots_report(text: str) -> dict:
    frames = 0
    items = 0
    builds = 0
    scene = ""
    pngs = []
    for line in text.splitlines():
        match = re.search(r"\bframes=(\d+)", line)
        if line.startswith("RUN ") and match:
            frames = max(frames, int(match.group(1)))
        match = re.search(r"SCENE build #(\d+)\s+[\d.]+ms items=(\d+)", line)
        if match:
            builds = max(builds, int(match.group(1)))
            items = max(items, int(match.group(2)))
        if line.startswith("SCENE source="):
            scene = line[len("SCENE source=") :].strip()
        if line.startswith("SHOT "):
            pngs.append(line.split(" ", 2)[1])
    return {"frames": frames, "builds": builds, "sceneItems": items, "scene": scene, "pngs": pngs}


def parse_data_probe(text: str) -> dict:
    rows = []
    errors = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split("\t")
        if len(parts) >= 3 and parts[1] == "ERR":
            errors.append({"source": parts[0], "detail": "\t".join(parts[2:])})
        elif len(parts) >= 2:
            rows.append({"source": parts[0], "state": parts[1]})
    return {"sources": rows, "errors": errors}


def run_headless_shots(
    binary: Path,
    policy: dict,
    *,
    fixtures: Path,
    out_dir: Path,
    port: int | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 180,
) -> dict:
    """Run `shots` with no DISPLAY and require real frames, scene items, and PNGs.

    With no `port` the kiosk paints from the packaged paint tables alone (the
    launcher's minimum condition); with a `port` it also drives its live data
    client against the Showcase server.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    command = [
        str(binary),
        "shots",
        "--vp",
        policy["proof"]["viewport"],
        "--seconds",
        f"{policy['proof']['seconds']:g}",
        "--out",
        str(out_dir),
        "--every",
        "500",
    ]
    if port is not None:
        command += ["--port", str(port)]
    run_env = {key: value for key, value in os.environ.items() if key != "DISPLAY"}
    run_env["DASHGO_KIOSK_FIXTURES"] = str(fixtures)
    run_env.pop("WAYLAND_DISPLAY", None)
    run_env.pop("XDG_SESSION_TYPE", None)
    if env:
        run_env.update(env)
    started = time.monotonic()
    completed = subprocess.run(command, capture_output=True, text=True, env=run_env, timeout=timeout, check=False)
    report = parse_shots_report(completed.stdout + "\n" + completed.stderr)
    png_bytes = []
    for path in sorted(row for row in out_dir.glob("frame-*.png")):
        if path.is_file():
            png_bytes.append(path.stat().st_size)
    evidence = {
        "command": "shots",
        "exitCode": completed.returncode,
        "durationMs": round((time.monotonic() - started) * 1000),
        "viewport": policy["proof"]["viewport"],
        **report,
        "pngBytes": png_bytes,
        "firstFrameSha256": file_sha256(Path(report["pngs"][0])) if report["pngs"] else "",
        "stderr": completed.stderr.strip()[-2000:],
    }
    return evidence


def headless_defects(evidence: dict, policy: dict) -> list[str]:
    defects = []
    if evidence.get("exitCode") != 0:
        defects.append(f"dashgo-kiosk shots exited {evidence.get('exitCode')}")
    if not evidence.get("scene") or evidence["scene"].startswith("empty frame"):
        defects.append("the kiosk did not build a live scene from the packaged paint tables")
    if int(evidence.get("frames") or 0) < policy["proof"]["minimumFrames"]:
        defects.append(
            f"the kiosk presented {evidence.get('frames')} frames; at least {policy['proof']['minimumFrames']} required"
        )
    if int(evidence.get("sceneItems") or 0) < policy["proof"]["minimumSceneItems"]:
        defects.append(
            f"the kiosk built {evidence.get('sceneItems')} scene items; at least "
            f"{policy['proof']['minimumSceneItems']} required"
        )
    if len(evidence.get("pngs") or []) < policy["proof"]["minimumFrames"]:
        defects.append("the kiosk wrote fewer frame images than required")
    if any(size < policy["proof"]["minimumPngBytes"] for size in evidence.get("pngBytes") or []):
        defects.append("a captured kiosk frame is smaller than the minimum plausible image size")
    return defects


def run_status_page(binary: Path, policy: dict, png_path: Path, *, timeout: int = 120) -> dict:
    """Render the native boot splash headlessly — the launcher's own first frame."""
    png_path.parent.mkdir(parents=True, exist_ok=True)
    if png_path.exists():
        png_path.unlink()
    command = [
        str(binary),
        "--scene-name",
        "splash",
        "--png",
        str(png_path),
        "--vp",
        policy["proof"]["viewport"],
    ]
    run_env = {key: value for key, value in os.environ.items() if key != "DISPLAY"}
    completed = subprocess.run(command, capture_output=True, text=True, env=run_env, timeout=timeout, check=False)
    return {
        "scene": "splash",
        "exitCode": completed.returncode,
        "pngBytes": png_path.stat().st_size if png_path.is_file() else 0,
        "pngSha256": file_sha256(png_path) if png_path.is_file() else "",
        "stderr": completed.stderr.strip()[-2000:],
    }


# --------------------------------------------------------------------------- #
# Scenario-connected proof
# --------------------------------------------------------------------------- #
def choose_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def http_get(url: str, timeout: float = 5.0) -> tuple[int, str]:
    """Read a loopback route. A refused connection is `(0, "")`, not an exception.

    The Showcase server binds a moment after it starts, so the readiness poll has
    to treat "not listening yet" exactly like "not ready yet".
    """
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 - loopback only
            return int(response.status), response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", "replace")
    except (urllib.error.URLError, ConnectionError, TimeoutError):
        return 0, ""


def scenario_environment(matrix: dict, data_root: Path) -> dict[str, str]:
    """The exact native activation environment Stage's plan uses, without private paths."""
    native = matrix["nativeContract"]
    activation = native["activation"]
    return {
        activation["runtimeProfile"]["environment"]: activation["runtimeProfile"]["value"],
        activation["scenarioManifest"]["environment"]: str(
            data_root / Path(activation["scenarioManifest"]["relativePath"]).relative_to("scenario/data")
        ),
        activation["dataRoot"]["environment"]: str(data_root),
    }


def wait_for_readiness(base_url: str, matrix: dict, *, attempts: int = 60, delay: float = 0.5) -> dict:
    readiness = matrix["nativeContract"]["readiness"]
    liveness = base_url + readiness["livenessPath"]
    status_url = base_url + readiness["statusPath"]
    deadline = time.monotonic() + attempts * delay
    last = ""
    while time.monotonic() < deadline:
        code, body = http_get(liveness)
        if code == 200:
            status_code, status_body = http_get(status_url)
            if status_code == 200:
                try:
                    return json.loads(status_body)
                except json.JSONDecodeError:
                    last = "status endpoint did not return JSON"
            else:
                last = f"status endpoint returned HTTP {status_code}"
        else:
            last = f"liveness endpoint returned HTTP {code}"
        time.sleep(delay)
    raise NativeKioskError(f"the staged Showcase server never became ready on loopback: {last}")


def scenario_defects(status: object, matrix: dict) -> list[str]:
    """Re-derive the native readiness the Studio plan requires, from the server's own report."""
    readiness = matrix["nativeContract"]["readiness"]
    if not isinstance(status, dict):
        return ["showcase status did not return a JSON object"]
    defects = []
    if status.get("profile") != readiness["profile"]:
        defects.append(f"showcase status profile is {status.get('profile')!r}; expected {readiness['profile']!r}")
    cache = status.get("cache")
    if not isinstance(cache, dict) or cache.get("rebuilt") is not True:
        defects.append("showcase status does not report a rebuilt cache")
    else:
        if int(cache.get("events") or 0) < readiness["cache"]["minimumEvents"]:
            defects.append("showcase status reports too few cached events")
        if int(cache.get("writebackCandidates") or 0) < readiness["cache"]["minimumWritebackCandidates"]:
            defects.append("showcase status reports too few writeback candidates")
    problems = status.get("problems")
    if problems:
        defects.append(f"showcase status reports problems: {problems}")
    return defects


def prove_scenario(
    binary: Path,
    policy: dict,
    *,
    base_url: str,
    port: int,
    fixtures: Path,
    out_dir: Path,
    timeout: int = 180,
) -> dict:
    """Exercise the kiosk's data client and frame loop against the running Showcase server."""
    out_dir.mkdir(parents=True, exist_ok=True)
    env = {key: value for key, value in os.environ.items() if key != "DISPLAY"}
    env["DASHGO_KIOSK_FIXTURES"] = str(fixtures)

    probe = subprocess.run(
        [str(binary), "data-probe", "--port", str(port)],
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        check=False,
    )
    parsed = parse_data_probe(probe.stdout)
    shots_dir = out_dir / "scenario"
    if shots_dir.exists():
        shutil.rmtree(shots_dir)
    frame_evidence = run_headless_shots(
        binary,
        policy,
        fixtures=fixtures,
        out_dir=shots_dir,
        port=port,
    )
    defensive = [{"source": row["source"], "state": row["state"]} for row in parsed["sources"][:24]]
    return {
        "baseUrl": base_url,
        "port": port,
        "dataProbe": {
            "command": "data-probe",
            "exitCode": probe.returncode,
            "sources": defensive,
            "sourceCount": len(parsed["sources"]),
            "errors": parsed["errors"],
        },
        "frames": frame_evidence["frames"],
        "sceneItems": frame_evidence["sceneItems"],
        "scene": frame_evidence["scene"],
        "firstFrameSha256": frame_evidence["firstFrameSha256"],
    }


def scenario_proof_defects(evidence: dict) -> list[str]:
    defects = []
    probe = evidence.get("dataProbe") or {}
    if probe.get("exitCode") != 0:
        defects.append(f"dashgo-kiosk data-probe exited {probe.get('exitCode')}")
    if int(probe.get("sourceCount") or 0) < 1:
        defects.append("dashgo-kiosk data-probe read no dashboard sources from the Showcase server")
    if probe.get("errors"):
        defects.append(f"dashgo-kiosk data-probe reported source errors: {probe['errors'][:4]}")
    if int(evidence.get("frames") or 0) < 1:
        defects.append("the connected kiosk frame loop presented no frames")
    return defects


# --------------------------------------------------------------------------- #
# Proof document
# --------------------------------------------------------------------------- #
def build_proof(
    *,
    dashgo_version: str,
    client: dict,
    headless: dict,
    status_page: dict,
    scenario: dict | None,
    policy: dict,
) -> dict:
    defects = headless_defects(headless, policy)
    if status_page.get("exitCode") != 0 or int(status_page.get("pngBytes") or 0) < policy["proof"]["minimumPngBytes"]:
        defects.append("the native boot splash did not render headlessly")
    if scenario is not None:
        defects.extend(scenario_proof_defects(scenario))
    payload = {
        "schema": PROOF_SCHEMA,
        "purpose": PROOF_PURPOSE,
        "dashGoVersion": dashgo_version,
        "result": "FAIL" if defects else "PASS",
        "client": {
            "binaryName": client["binaryName"],
            "binarySha256": client["sha256"],
            "elf": client["elf"],
            "rustToolchain": policy["rustToolchain"],
            "cargoTarget": policy["cargoTarget"],
            "runtimeData": client["runtimeData"],
        },
        "headless": headless,
        "statusPage": status_page,
        "scenario": scenario,
        "defects": defects,
    }
    return payload


def validate_proof(payload: object, *, dashgo_version: str | None = None) -> list[str]:
    """Return defects for a native-client proof document produced by a Linux lane."""
    if not isinstance(payload, dict):
        return ["native client proof must be a JSON object"]
    defects = []
    if payload.get("schema") != PROOF_SCHEMA:
        defects.append(f"native client proof schema must be {PROOF_SCHEMA}")
    if payload.get("purpose") != PROOF_PURPOSE:
        defects.append(f"native client proof purpose must be {PROOF_PURPOSE!r}")
    if payload.get("result") != "PASS":
        defects.append("native client proof did not report PASS")
    if isinstance(payload.get("defects"), list) and payload["defects"]:
        defects.append("native client proof still lists defects: " + "; ".join(str(row) for row in payload["defects"][:4]))
    version = payload.get("dashGoVersion")
    if numeric_version(version) is None:
        defects.append("native client proof has no Dash-Go version")
    elif dashgo_version is not None and str(version) != str(dashgo_version):
        defects.append(f"native client proof is for Dash-Go {version}; expected {dashgo_version}")
    client = payload.get("client")
    if not isinstance(client, dict):
        defects.append("native client proof has no client identity")
        return defects
    name = client.get("binaryName")
    if not isinstance(name, str) or not BINARY_PATTERN.fullmatch(name):
        defects.append("native client proof does not name a dashgo-kiosk-linux-<arch> binary")
    sha = client.get("binarySha256")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        defects.append("native client proof has no kiosk binary SHA-256")
    elf = client.get("elf")
    if not isinstance(elf, dict):
        defects.append("native client proof has no ELF identity")
    else:
        if elf.get("interpreter") is not False:
            defects.append("the proven kiosk binary still needs a dynamic loader")
        if elf.get("machine") not in {"x86_64", "aarch64", "i386", "arm"}:
            defects.append(f"the proven kiosk binary has an unexpected ELF machine {elf.get('machine')!r}")
    data = client.get("runtimeData")
    if not isinstance(data, dict) or not data.get("sha256") or int(data.get("fileCount") or 0) < 2:
        defects.append("native client proof has no kiosk-data identity")
    headless = payload.get("headless")
    if not isinstance(headless, dict) or int(headless.get("frames") or 0) < 1 or int(headless.get("sceneItems") or 0) < 1:
        defects.append("native client proof has no headless frame evidence")
    if not isinstance(payload.get("statusPage"), dict):
        defects.append("native client proof has no native status-page evidence")
    scenario = payload.get("scenario")
    if not isinstance(scenario, dict):
        defects.append("native client proof has no connected scenario run")
    elif int(((scenario.get("dataProbe") or {}).get("sourceCount")) or 0) < 1:
        defects.append("native client proof records no dashboard sources read from the Showcase server")
    return defects


def write_proof(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
