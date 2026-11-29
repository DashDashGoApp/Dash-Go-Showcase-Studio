#!/usr/bin/env python3
"""Fail-closed GitHub Actions package-candidate staging engine for Dash-Go Showcase Studio."""
from __future__ import annotations

import argparse
import concurrent.futures
import dataclasses
import datetime as dt
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback
from pathlib import Path

SOURCE_ROOT = Path(__file__).resolve().parents[1]
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from tools import native_kiosk
from tools.native_kiosk import NativeKioskError
from tools.showcase_runtime_contract import (
    RuntimeContractMatrixError,
    load_runtime_contract_matrix,
    native_contract_error_message,
    native_contract_name,
    native_runtime_plan_evidence,
    matrix_path,
)

sys.dont_write_bytecode = True

WINDOWS_PAYLOAD_LAYOUT = "windows-curated-v1"
WINDOWS_PAYLOAD_MANIFEST = "INSTALLER_CONTENTS.json"
WINDOWS_RUNTIME_ROOT_FILES = ("VERSION", "index.html", "themes.list")
WINDOWS_RUNTIME_TREES = ("base", "release", "ui")
WINDOWS_STAGE_REQUIRED_FILES = (
    "dash-go-showcase-studio.exe",
    "dash-go-showcase-studio.exe.manifest",
    "STUDIO_RUNTIME.json",
    WINDOWS_PAYLOAD_MANIFEST,
    "NOTICE.md",
    "LICENSE",
    "DASH-GO-THIRD-PARTY-NOTICES.md",
    "WHAT-STUDIO-DOES-LOCALLY.txt",
    "assets/branding/dash-go-showcase-studio.ico",
    "runtime/app/VERSION",
    "runtime/app/index.html",
    "runtime/app/themes.list",
    "runtime/app/bin/dash-go-showcase-server.exe",
    "runtime/app/bin/dash-go-showcase-server.exe.manifest",
)
WINDOWS_RUNTIME_PREFIXES = tuple(f"runtime/app/{name}/" for name in WINDOWS_RUNTIME_TREES)
WINDOWS_DISALLOWED_SUFFIXES = frozenset({".bat", ".cmd", ".go", ".mjs", ".ps1", ".py", ".pyc", ".sh", ".test", ".zip", ".tar", ".gz"})
MUTABLE_STATE_DISALLOWED_SUFFIXES = frozenset({".bat", ".cmd", ".cjs", ".com", ".dll", ".exe", ".js", ".jse", ".mjs", ".ps1", ".py", ".pyc", ".sh", ".vbs", ".wsf", ".wsh"})
MUTABLE_STATE_ALLOWED_SCRIPT_PATHS = frozenset({"scenario/data/config/config.local.js"})
WINDOWS_AS_INVOKER_MANIFEST = """<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>
<assembly xmlns=\"urn:schemas-microsoft-com:asm.v1\" manifestVersion=\"1.0\">
  <trustInfo xmlns=\"urn:schemas-microsoft-com:asm.v3\">
    <security>
      <requestedPrivileges>
        <requestedExecutionLevel level=\"asInvoker\" uiAccess=\"false\"/>
      </requestedPrivileges>
    </security>
  </trustInfo>
</assembly>
"""

SHOWCASE_OVERLAY_GO_FILES = (
    "cmd/dashboard-control-server/showcase_mode.go",
    "cmd/dashboard-control-server/showcase_calendar_sandbox.go",
    "cmd/dashboard-control-server/portable_runtime_unix.go",
    "cmd/dashboard-control-server/portable_runtime_windows.go",
    "internal/platform/disk_free_unix.go",
    "internal/platform/disk_free_windows.go",
    "internal/platform/terminal_detach_unix.go",
    "internal/platform/terminal_detach_windows.go",
)


class BuildFailure(RuntimeError):
    def __init__(self, phase: str, kind: str, message: str, *, exit_code: int | None = None, log: Path | None = None):
        super().__init__(message)
        self.phase = phase
        self.kind = kind
        self.exit_code = exit_code
        self.log = log


@dataclasses.dataclass(frozen=True)
class PerformancePlan:
    requested: str
    effective: str
    visible_cpus: int
    visible_memory_mib: int
    cpu_budget: int
    test_p: int
    test_gomaxprocs: int
    cross_workers: int
    cross_gomaxprocs: int
    static_workers: int

    def as_json(self) -> dict[str, int | str]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class Context:
    source: Path
    kit: Path
    work: Path
    go: str
    node: str
    cargo: str
    targets: tuple[str, ...]
    trace: bool
    manifest: dict
    events_path: Path
    logs: Path
    started: float
    build_id: str
    plan: PerformancePlan
    showcase_runtime_mode: str = "unknown"
    native_runtime_plan: dict | None = None
    native_client_policy: dict | None = None
    native_client: dict | None = None
    lock: threading.Lock = dataclasses.field(default_factory=threading.Lock)
    timings: list[dict[str, int | str]] = dataclasses.field(default_factory=list)

    @property
    def version(self) -> str:
        return str(self.manifest["studioVersion"])

    @property
    def dashgo_version(self) -> str:
        return str(self.manifest["dashGoVersion"])

    @property
    def release_package_version(self) -> str:
        raw = self.manifest.get("releasePackageVersion", self.version)
        return str(raw)

    @property
    def dashgo_root(self) -> str:
        return f"dash-go-source-{self.dashgo_version}"


def now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def safe_text(text: str, maximum: int = 5000) -> str:
    text = text.replace("\x00", "")
    return text if len(text) <= maximum else "[... output truncated ...]\n" + text[-maximum:]


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def event(ctx: Context, *, phase: str, status: str, step: str, detail: str = "", duration_ms: int | None = None, log: Path | None = None, exit_code: int | None = None) -> None:
    row = {"at": now_utc(), "phase": phase, "status": status, "step": step, "detail": detail, "durationMs": duration_ms, "exitCode": exit_code, "log": str(log) if log else ""}
    with ctx.lock:
        ctx.events_path.parent.mkdir(parents=True, exist_ok=True)
        with ctx.events_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")


def phase(ctx: Context, number: int, title: str):
    label = f"{number:02d} {title}"
    class Runner:
        def __enter__(self):
            self.started = time.monotonic()
            print(f"== [{label}]")
            event(ctx, phase=label, status="started", step=title)
            return label
        def __exit__(self, exc_type, exc, tb):
            elapsed = round((time.monotonic() - self.started) * 1000)
            ctx.timings.append({"phase": label, "durationMs": elapsed, "result": "PASS" if exc is None else "FAIL"})
            if exc is None:
                print(f"   PASS ({elapsed / 1000:.1f}s)")
                event(ctx, phase=label, status="passed", step=title, duration_ms=elapsed)
                return False
            if isinstance(exc, BuildFailure):
                if not exc.phase:
                    exc.phase = label
                event(ctx, phase=label, status="failed", step=title, detail=str(exc), duration_ms=elapsed, log=exc.log, exit_code=exc.exit_code)
            else:
                event(ctx, phase=label, status="failed", step=title, detail=str(exc), duration_ms=elapsed)
            return False
    return Runner()


def run(ctx: Context, phase_name: str, command: list[str], *, cwd: Path, env: dict[str, str] | None = None, timeout: int = 1800) -> str:
    safe = re.sub(r"[\r\n]+", " ", " ".join(command))
    slug = re.sub(r"[^a-z0-9]+", "-", phase_name.lower()).strip("-")
    log_path = ctx.logs / f"{slug}.log"
    merged = os.environ.copy()
    merged.update({"GOTOOLCHAIN": "local", "LC_ALL": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"})
    if env:
        merged.update(env)
    started = time.monotonic()
    with ctx.lock:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8", errors="replace") as log:
            log.write(f"$ {safe}\n$ cwd: {cwd}\n\n")
    try:
        with log_path.open("a", encoding="utf-8", errors="replace") as log:
            proc = subprocess.run(command, cwd=cwd, env=merged, stdout=log, stderr=subprocess.STDOUT, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise BuildFailure(phase_name, "Timeout", f"command exceeded {timeout}s: {safe}", log=log_path) from exc
    duration = round((time.monotonic() - started) * 1000)
    if ctx.trace:
        print(f"   > {safe}")
    if proc.returncode != 0:
        tail = safe_text(log_path.read_text(encoding="utf-8", errors="replace"), 4000)
        raise BuildFailure(phase_name, "Command failure", f"command failed with exit code {proc.returncode}: {safe}\n{tail}", exit_code=proc.returncode, log=log_path)
    event(ctx, phase=phase_name, status="command-passed", step=command[0], detail=safe, duration_ms=duration, log=log_path, exit_code=0)
    return log_path.read_text(encoding="utf-8", errors="replace")


def need_file(path: Path, what: str, phase_name: str) -> None:
    if not path.is_file():
        raise BuildFailure(phase_name, "Missing input", f"{what} is missing: {path}")


def assert_private_state_has_no_unapproved_executables_or_scripts(state: Path, phase_name: str) -> None:
    disallowed = [
        relative
        for path in sorted(state.rglob("*"), key=lambda item: item.as_posix())
        if path.is_file()
        for relative in (path.relative_to(state).as_posix(),)
        if path.suffix.lower() in MUTABLE_STATE_DISALLOWED_SUFFIXES
        and relative not in MUTABLE_STATE_ALLOWED_SCRIPT_PATHS
    ]
    if disallowed:
        shown = ", ".join(disallowed[:8])
        suffix = "" if len(disallowed) <= 8 else ", ..."
        raise BuildFailure(phase_name, "State safety", f"Linux package self-test created an unapproved executable or script below its private state: {shown}{suffix}")


def prepare_work_directory(work: Path) -> None:
    if not work.exists():
        work.mkdir(parents=True, mode=0o700)
        return
    if not work.is_dir():
        raise SystemExit(f"BUILD INVOCATION ERROR: work path exists but is not a directory: {work}")
    entries = sorted(work.iterdir(), key=lambda item: item.name.lower())
    if entries:
        shown = ", ".join(entry.name for entry in entries[:8])
        suffix = "" if len(entries) <= 8 else ", ..."
        raise SystemExit(f"BUILD INVOCATION ERROR: work directory must be new or an empty caller-provisioned transaction root: {work}; found: {shown}{suffix}")


def safe_extract(source: Path, target: Path, expected_root: str, phase_name: str) -> None:
    with tarfile.open(source, "r:gz") as tar:
        members = tar.getmembers()
        roots: set[str] = set()
        for member in members:
            name = member.name.replace("\\", "/")
            if not name or name.startswith("/") or name.startswith("../") or "/../" in name:
                raise BuildFailure(phase_name, "Unsafe archive", f"unsafe source archive path: {member.name}")
            if member.issym() or member.islnk() or not (member.isdir() or member.isfile()):
                raise BuildFailure(phase_name, "Unsafe archive", f"unsupported member in source archive: {member.name}")
            roots.add(name.split("/", 1)[0])
        if roots != {expected_root}:
            raise BuildFailure(phase_name, "Unsafe archive", f"unexpected Dash-Go archive roots: {sorted(roots)}; expected {expected_root}")
        try:
            tar.extractall(target, filter="fully_trusted")
        except TypeError:
            tar.extractall(target)


def remove_mutable_runtime_data(app: Path, phase_name: str) -> None:
    for relative in ("config", "calendars", "cache", "logs", "releases"):
        candidate = app / relative
        if candidate.exists():
            shutil.rmtree(candidate)
    forbidden = (".dashboard-control.env", ".dashboard-pin", ".dashboard-todo.json")
    for root, dirs, files in os.walk(app):
        dirs[:] = [d for d in dirs if d not in {".git", "__pycache__"}]
        for name in files:
            if name in forbidden or name.endswith(".pyc"):
                raise BuildFailure(phase_name, "Payload safety", f"mutable or cache file remains in runtime payload: {Path(root, name).relative_to(app)}")


def copy_tree_clean(source: Path, destination: Path) -> None:
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(source, destination, symlinks=False, copy_function=shutil.copy2)


def check_payload_tree(root: Path, phase_name: str) -> None:
    banned_dirs = {".git", "config", "calendars", "cache", "logs", "releases", "__pycache__"}
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if any(part in banned_dirs for part in rel.parts):
            raise BuildFailure(phase_name, "Payload safety", f"runtime payload contains forbidden mutable/cache path: {rel}")
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise BuildFailure(phase_name, "Payload safety", f"runtime payload contains unsupported filesystem entry: {rel}")
        if path.is_file() and path.suffix in {".pyc", ".test"}:
            raise BuildFailure(phase_name, "Payload safety", f"runtime payload contains forbidden generated file: {rel}")


def parse_targets(value: str) -> tuple[str, ...]:
    rows = tuple(item.strip().lower() for item in value.split(",") if item.strip())
    if not rows or any(item not in {"windows", "linux"} for item in rows):
        raise argparse.ArgumentTypeError("targets must be Windows, Linux, or Windows,Linux")
    return tuple(dict.fromkeys(rows))


def memory_mib() -> int:
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) // 1024
    except OSError:
        pass
    return 0


def resolve_plan(requested: str) -> PerformancePlan:
    cpu = max(1, os.cpu_count() or 1)
    memory = memory_mib()
    requested = requested.lower()
    if requested == "auto":
        effective = "desktop" if cpu >= 12 and memory >= 12 * 1024 else "safe"
    elif requested == "max" and (cpu < 12 or memory < 8 * 1024):
        effective = "desktop" if cpu >= 8 and memory >= 6 * 1024 else "safe"
    else:
        effective = requested
    if effective == "safe":
        return PerformancePlan(requested, effective, cpu, memory, min(4, cpu), min(4, cpu), min(4, cpu), 1, min(4, cpu), min(2, cpu))
    if effective == "desktop":
        workers = 4 if memory >= 16 * 1024 else 2
        return PerformancePlan(requested, effective, cpu, memory, min(16, cpu), min(12, cpu), min(12, cpu), workers, min(8, cpu), min(8, cpu))
    workers = 4 if memory >= 12 * 1024 else 2
    return PerformancePlan(requested, effective, cpu, memory, min(30, cpu), min(24, cpu), min(24, cpu), workers, min(10, cpu), min(12, cpu))


def planned_env(ctx: Context, *, cross: bool = False) -> dict[str, str]:
    return {"GOMAXPROCS": str(ctx.plan.cross_gomaxprocs if cross else ctx.plan.test_gomaxprocs)}


def go_test_network_env(ctx: Context) -> dict[str, str]:
    sink = "http://127.0.0.1:9"
    return {**planned_env(ctx), "HTTP_PROXY": sink, "HTTPS_PROXY": sink, "ALL_PROXY": sink, "http_proxy": sink, "https_proxy": sink, "all_proxy": sink, "NO_PROXY": "localhost,127.0.0.1,::1", "no_proxy": "localhost,127.0.0.1,::1"}


def validate_manifest(ctx: Context) -> None:
    required = ("schema", "studioVersion", "dashGoVersion", "dashGoSourceArchive", "dashGoSourceSha256", "goToolchain", "supportedTargets")
    for key in required:
        if key not in ctx.manifest:
            raise BuildFailure("", "Manifest", f"studio.manifest.json missing {key}")
    if ctx.manifest.get("schema") != 1:
        raise BuildFailure("", "Manifest", "studio.manifest.json schema must be 1")
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:-test\.\d+)?", str(ctx.manifest.get("studioVersion", ""))):
        raise BuildFailure("", "Manifest", "studioVersion must use X.Y.Z or X.Y.Z-test.N")
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:-beta\.\d+)?", str(ctx.manifest.get("dashGoVersion", ""))):
        raise BuildFailure("", "Manifest", "dashGoVersion must use X.Y.Z or X.Y.Z-beta.N")
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:-(?:test\.\d+|r[1-9]\d*))?", ctx.release_package_version):
        raise BuildFailure("", "Manifest", "releasePackageVersion must use X.Y.Z, X.Y.Z-rN, or X.Y.Z-test.N")
    if "releasePackageVersion" in ctx.manifest:
        if "-beta." in ctx.dashgo_version:
            numeric = ctx.dashgo_version.split("-beta.", 1)[0]
            if not re.fullmatch(re.escape(numeric) + r"-test\.[1-9]\d*", ctx.release_package_version):
                raise BuildFailure("", "Manifest", "beta native candidate releasePackageVersion must use Dash-Go numeric core plus -test.N")
        else:
            expected = re.escape(ctx.dashgo_version)
            if not re.fullmatch(expected + r"(?:-r[1-9]\d*)?", ctx.release_package_version):
                raise BuildFailure("", "Manifest", "stable releasePackageVersion must equal dashGoVersion or dashGoVersion-rN")
    if ctx.manifest.get("goToolchain") != "1.26.5":
        raise BuildFailure("", "Manifest", "this Builder requires Go 1.26.5")
    if str(ctx.manifest.get("dashGoSourceArchive")) != f"engine/Dash-Go_{ctx.dashgo_version}_source.tar.gz":
        raise BuildFailure("", "Manifest", "Dash-Go archive path must match the pinned dashGoVersion")
    try:
        ctx.native_client_policy = native_kiosk.load_policy(ctx.manifest)
    except NativeKioskError as exc:
        # Pre-2.0.0 baselines predate the native kiosk; anything else must carry
        # the build policy because the native-client proof is mandatory for it.
        if native_kiosk.native_client_required(ctx.dashgo_version):
            raise BuildFailure("", "Native client", str(exc)) from exc
        ctx.native_client_policy = None


def source_privacy_sanity(ctx: Context) -> None:
    forbidden = ("Pontoon Beach", "Edwardsville", "Wood River", "killersofas.com")
    for root in (ctx.source / "README.md", ctx.source / "CURRENT_STATE.md", ctx.source / "internal", ctx.source / "packaging"):
        candidates = [root] if root.is_file() else list(root.rglob("*"))
        for path in candidates:
            if not path.is_file() or path.suffix.lower() in {".tar", ".gz", ".ico", ".png"}:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            for token in forbidden:
                if token.lower() in text.lower():
                    raise BuildFailure("", "Privacy audit", f"Studio-owned source contains prohibited private/default reference {token!r}: {path.relative_to(ctx.source)}")


def native_showcase_contract(app: Path) -> tuple[dict, dict] | None:
    try:
        matrix = load_runtime_contract_matrix(SOURCE_ROOT)
    except RuntimeContractMatrixError as exc:
        raise BuildFailure("Select Dash-Go Showcase runtime", "Runtime contract matrix", str(exc)) from exc
    path = app / str(matrix["nativeContract"]["declarationPath"])
    if not path.exists():
        return None
    if not path.is_file():
        raise BuildFailure("Select Dash-Go Showcase runtime", "Native contract", f"{path.name} is not a regular file")
    try:
        contract = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise BuildFailure("Select Dash-Go Showcase runtime", "Native contract", f"cannot read Showcase contract: {exc}") from exc
    message = native_contract_error_message(contract, matrix, context="Dash-Go Showcase contract")
    if message is not None:
        raise BuildFailure("Select Dash-Go Showcase runtime", "Native contract", message)
    return contract, matrix


def verify_native_showcase_runtime_contract(app: Path, contract: dict, matrix: dict) -> None:
    phase_name = "Native Showcase Contract v1"
    if contract.get("contract") != native_contract_name(matrix):
        raise BuildFailure(phase_name, "Native contract", "unexpected native Showcase contract")
    for relative in SHOWCASE_OVERLAY_GO_FILES:
        if (app / relative).exists():
            raise BuildFailure(phase_name, "Legacy bridge", f"native Showcase candidate must not carry legacy overlay source: {relative}")
    required = (
        "cmd/dashboard-control-server/showcase_contract.go",
        "cmd/dashboard-control-server/showcase_contract_calendar.go",
        "cmd/dashboard-control-server/showcase_contract_http.go",
        "release/showcase-contract.json",
    )
    for relative in required:
        need_file(app / relative, f"native Showcase contract source {relative}", phase_name)


def select_native_client(ctx: Context, app: Path) -> None:
    """Bind the candidate's dashgo-kiosk client, or fail closed for a 2.0.0 handoff.

    Pre-2.0.0 baselines have no crate and keep the browser-only contract. A
    candidate that carries the crate is always proven: Studio may not report a
    native-client-capable Dash-Go release it never ran.
    """
    required = native_kiosk.native_client_required(ctx.dashgo_version)
    if not native_kiosk.crate_present(app):
        if required:
            raise BuildFailure(
                "Native client",
                "Native client",
                f"Dash-Go {ctx.dashgo_version} must ship the dashgo-kiosk crate at app/kiosk; the source handoff has none",
            )
        print(f"Native client: not applicable to Dash-Go {ctx.dashgo_version} (no app/kiosk crate)")
        return
    if "linux" not in ctx.targets:
        raise BuildFailure(
            "Native client",
            "Native client",
            "the native client proof runs the Linux client; a Windows-only stage cannot exercise dashgo-kiosk",
        )
    if ctx.native_client_policy is None:
        raise BuildFailure(
            "Native client",
            "Native client",
            "the candidate carries app/kiosk but studio.manifest.json declares no nativeClient policy",
        )
    # Build output never ships: drop it before the tree is measured, copied, or
    # packaged (a stale cargo target can be tens of gigabytes).
    shutil.rmtree(app / "kiosk" / "target", ignore_errors=True)
    try:
        source = native_kiosk.verify_staged_client(app, ctx.native_client_policy)
    except NativeKioskError as exc:
        raise BuildFailure("Native client", "Native client", str(exc)) from exc
    ctx.native_client = {"source": source, "binary": None, "runtimeData": None, "proof": None}
    print(
        "Native client: dashgo-kiosk "
        f"{source['rustToolchain']} -> {ctx.native_client_policy['cargoTarget']}; "
        f"{len(source['styleTables'])} paint tables"
    )


def build_native_client(ctx: Context, app: Path) -> Path:
    """Build the static musl kiosk for the packaged Linux lane."""
    if ctx.native_client is None or ctx.native_client_policy is None:
        raise BuildFailure("Native client build", "Native client", "native client was not selected from the staged source")
    target_dir = ctx.work / "cargo-target"
    binary = native_kiosk.build_client(
        app,
        ctx.native_client_policy,
        cargo=ctx.cargo,
        target_dir=target_dir,
        log_path=ctx.logs / "dashgo-kiosk-build.log",
        env=planned_env(ctx, cross=True),
    )
    output = ctx.work / "binaries" / "linux" / str(ctx.native_client_policy["binaryName"])
    output.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(binary, output)
    output.chmod(0o755)
    if sha256(binary) != sha256(output):
        raise BuildFailure("Native client build", "Integrity", "the kiosk binary changed while it was exported to the build tree")
    try:
        identity = native_kiosk.verify_binary_identity(output, ctx.native_client_policy)
    except NativeKioskError as exc:
        raise BuildFailure("Native client build", "Native client", str(exc)) from exc
    ctx.native_client["binary"] = identity
    print(f"Native client binary: {output.name} sha256={identity['sha256'][:16]}... ({identity['elf']['sizeBytes']} bytes)")
    return output


def verify_showcase_overlay_formatting(ctx: Context, app: Path) -> None:
    gofmt = str(Path(ctx.go).with_name("gofmt"))
    files = [str(app / relative) for relative in SHOWCASE_OVERLAY_GO_FILES]
    for path in files:
        need_file(Path(path), f"Showcase overlay Go source {path}", "Showcase overlay formatting")
    output = run(ctx, "Showcase overlay formatting verification", [gofmt, "-l", *files], cwd=app, env=planned_env(ctx), timeout=300)
    bad = [line.strip() for line in output.splitlines() if line.strip() and not line.startswith("$")]
    if bad:
        raise BuildFailure("Showcase overlay formatting verification", "Formatting", "gofmt would change generated Showcase overlay files: " + ", ".join(bad[:20]))


def js_syntax_checks(ctx: Context, app: Path) -> None:
    files = sorted((app / "ui/js").glob("*.js"))
    if not files:
        raise BuildFailure("", "Generated assets", "Dash-Go JavaScript sources are missing")
    def check(path: Path) -> None:
        run(ctx, f"JavaScript syntax {path.name}", [ctx.node, "--check", str(path)], cwd=app, timeout=120)
    with concurrent.futures.ThreadPoolExecutor(max_workers=ctx.plan.static_workers) as pool:
        futures = [pool.submit(check, path) for path in files]
        for future in futures:
            future.result()


def showcase_tour_guard_view_contract(
    ctx: Context,
    app: Path,
    native_contract: dict | None,
    native_contract_matrix: dict | None,
) -> None:
    native = native_contract is not None
    if native_contract is not None:
        if native_contract_matrix is None:
            raise BuildFailure(
                "Native Showcase Contract v1",
                "Runtime contract matrix",
                "native Showcase contract selection is missing its validated runtime-contract matrix",
            )
        verify_native_showcase_runtime_contract(app, native_contract, native_contract_matrix)
    phase_name = "Showcase Tour, guard, and viewport contract"
    js_manifest = json.loads((app / "ui/js/bundle.manifest.json").read_text(encoding="utf-8"))
    app_sources = js_manifest.get("bundles", {}).get("app")
    if not isinstance(app_sources, list):
        raise BuildFailure(phase_name, "Manifest", "staged browser manifest has no app bundle list")
    expected_tail = ["family-board-footer.js", "showcase-tour.js", "showcase-view.js", "showcase-calendar-sandbox.js"]
    if app_sources[-len(expected_tail):] != expected_tail:
        raise BuildFailure(phase_name, "Manifest", f"staged app bundle tail must be {expected_tail}, found {app_sources[-len(expected_tail):]}")
    css_manifest = json.loads((app / "ui/css/bundle.manifest.json").read_text(encoding="utf-8"))
    dashboard_sources = css_manifest.get("bundles", {}).get("dashboard")
    if not isinstance(dashboard_sources, list) or dashboard_sources[-1:] != ["dashboard/showcase-studio.css"]:
        raise BuildFailure(phase_name, "Manifest", "staged dashboard CSS must end with dashboard/showcase-studio.css")
    files = {
        "tour": app / "ui/js/showcase-tour.js",
        "view": app / "ui/js/showcase-view.js",
        "style": app / "ui/css/dashboard/showcase-studio.css",
        "calendar": app / "ui/js/showcase-calendar-sandbox.js",
        "mode": app / "cmd/dashboard-control-server/showcase_studio_extension.go" if native else app / "cmd/dashboard-control-server/showcase_mode.go",
        "calendarMode": app / "cmd/dashboard-control-server/showcase_studio_calendar.go" if native else app / "cmd/dashboard-control-server/showcase_calendar_sandbox.go",
        "location": app / "ui/js/control-location-lock.js",
        "navigation": app / "ui/js/control-navigation.js",
    }
    for label, path in files.items():
        need_file(path, f"staged Showcase {label} source", phase_name)
    tour = files["tour"].read_text(encoding="utf-8")
    view = files["view"].read_text(encoding="utf-8")
    mode = files["mode"].read_text(encoding="utf-8")
    calendar = files["calendar"].read_text(encoding="utf-8")
    calendar_mode = files["calendarMode"].read_text(encoding="utf-8")
    location = files["location"].read_text(encoding="utf-8")
    navigation = files["navigation"].read_text(encoding="utf-8")
    for token in (
        "clearPrimarySurface", "openOnly", "dashboardListsDockEnable", "dashboardListsDockDisable",
        "Sample Weather Alert — Studio Preview", "showcaseStudioLocationLocked", "Ah ah ah, you didn’t say the magic word.",
        "/api/return-home", "pagehide",
    ):
        if token not in tour:
            raise BuildFailure(phase_name, "Tour contract", f"staged Tour is missing {token!r}")
    for token in (
        "/api/viewport",
        "Clean View",
        "Presentation Fit",
        "Use this display · high-DPI",
        "Device previews preserve the selected CSS aspect ratio",
        "scalePercent",
        "hostWidth",
        "wall-landscape",
        "laptop",
        "wide-tablet",
        "portrait-wall",
        "portrait-tablet",
        "portrait-four-three",
    ):
        if token not in view:
            raise BuildFailure(phase_name, "Viewport contract", f"staged Showcase View is missing {token!r}")
    for retired in ("compact-touch", "compact-portrait"):
        if retired in view:
            raise BuildFailure(
                phase_name,
                "Viewport contract",
                f"staged Showcase View still exposes retired live preset {retired!r}",
            )
    geocode_token = "showcaseStudioGeocode" if native else "showcaseGeocode"
    guard_tokens = ["studio_location_locked", "studio_system_action_locked", "studio_file_import_locked", "studio_external_integration_locked", "studio_security_locked", geocode_token]
    if native:
        guard_tokens.extend(["showcaseStudioWeatherPayload", "showcaseStudioEventMapLookup", "showcase-fixture"])
    for token in guard_tokens:
        if token not in mode:
            raise BuildFailure(phase_name, "Studio guard", f"staged guard is missing {token!r}")
    for token in ("showcaseMoveCalendarEvent", "showcaseDeleteCalendarSeries", "/api/calendar/event/move", "/api/calendar/event/series/delete"):
        if token not in calendar:
            raise BuildFailure(phase_name, "Session calendar contract", f"staged Studio calendar sandbox is missing {token!r}")
    for token in ("showcaseCalendarMove", "showcaseCalendarDeleteSeries", "showcaseSessionCalendarMessage"):
        if token not in calendar_mode:
            raise BuildFailure(phase_name, "Session calendar contract", f"staged Studio calendar runtime is missing {token!r}")
    if native:
        for token in ("showcaseWritableCalendarSource", "showcaseStudioSystemUpdateStatus", "showcaseStudioUpdateAvailability"):
            if token not in mode:
                raise BuildFailure(phase_name, "Native extension contract", f"staged native Studio extension is missing {token!r}")
        writeback = (app / "cmd/dashboard-control-server/calendar_writeback.go").read_text(encoding="utf-8")
        for token in ('"sync": "session"', "showcaseSessionCalendarMessage"):
            if token not in writeback:
                raise BuildFailure(phase_name, "Session calendar contract", f"staged native calendar writeback is missing {token!r}")
    if not native:
        runtime_main = (app / "cmd/dashboard-control-server/main.go").read_text(encoding="utf-8")
        for token in (
            "data := dashGoShowcaseDataRoot(dash)",
            "configDir: filepath.Join(data, \"config\")",
            "calDir: filepath.Join(data, \"calendars\")",
            "cacheDir: filepath.Join(data, \"cache\")",
            "logDir: filepath.Join(data, \"logs\")",
            "fontsDir: filepath.Join(data, \"fonts\")",
        ):
            if token not in runtime_main:
                raise BuildFailure(phase_name, "Runtime data-root contract", f"staged Showcase runtime is missing {token!r}")
        for retired in (
            "configDir: filepath.Join(dash, \"config\")",
            "calDir: filepath.Join(dash, \"calendars\")",
            "cacheDir: filepath.Join(dash, \"cache\")",
            "logDir: filepath.Join(dash, \"logs\")",
            "fontsDir: filepath.Join(dash, \"fonts\")",
        ):
            if retired in runtime_main:
                raise BuildFailure(phase_name, "Runtime data-root contract", f"staged Showcase runtime still writes mutable data under its install root: {retired}")
        for token in ("DASHGO_SHOWCASE_DATA_ROOT", "dashGoShowcaseDataRoot"):
            if token not in mode:
                raise BuildFailure(phase_name, "Runtime data-root contract", f"staged Showcase mode overlay is missing {token!r}")
    if "showcaseStudioLocationLocked" not in location:
        raise BuildFailure(phase_name, "Location lock", "staged location editor does not map Studio lock response to its modal")
    summary_start = navigation.find("function bindCtrlSummaryTaps()")
    summary_end = navigation.find("\nasync function loadCtrlSection", summary_start)
    if summary_start < 0 or summary_end < 0:
        raise BuildFailure(phase_name, "Dashboard Control", "staged native-summary contract is missing")
    summary_body = navigation[summary_start:summary_end]
    if "bindTap(" in summary_body or "d.open=!d.open" in summary_body:
        raise BuildFailure(phase_name, "Dashboard Control", "staged Dashboard Control summary still has a competing custom toggle")


def build_host(ctx: Context, target: str, output: Path, *, gui: bool = False) -> None:
    env = {**planned_env(ctx, cross=True), "GOOS": target, "GOARCH": "amd64", "CGO_ENABLED": "0"}
    command = [ctx.go, "build", "-trimpath", "-buildvcs=false"]
    label = f"Build Studio host {target}"
    if gui:
        if target != "windows":
            raise BuildFailure("Build Studio host", "Invocation", "GUI host is only valid for Windows")
        command += ["-ldflags", "-H=windowsgui"]
        label += " GUI"
    elif target == "windows":
        label += " CLI"
    command += ["-o", str(output), "./cmd/dash-go-showcase-studio"]
    run(ctx, label, command, cwd=ctx.source, env=env, timeout=900)


def pe_subsystem(path: Path) -> int:
    data = path.read_bytes()
    if len(data) < 0x40 or data[:2] != b"MZ":
        raise BuildFailure("Windows launcher inspection", "Architecture", f"not a PE executable: {path}")
    offset = int.from_bytes(data[0x3C:0x40], "little")
    optional = offset + 24
    if optional + 72 > len(data) or data[offset:offset+4] != b"PE\0\0":
        raise BuildFailure("Windows launcher inspection", "Architecture", f"invalid PE headers: {path}")
    return int.from_bytes(data[optional+68:optional+70], "little")


def build_engine(ctx: Context, app: Path, target: str, output: Path) -> None:
    env = {**planned_env(ctx, cross=True), "GOOS": target, "GOARCH": "amd64", "CGO_ENABLED": "0"}
    run(ctx, f"Build Showcase server {target}", [ctx.go, "build", "-trimpath", "-buildvcs=false", "-o", str(output), "./cmd/dashboard-control-server"], cwd=app, env=env, timeout=1200)


def copy_windows_runtime_payload(staged_app: Path, runtime_app: Path, engine: Path) -> Path:
    if runtime_app.exists():
        shutil.rmtree(runtime_app)
    runtime_app.mkdir(parents=True, exist_ok=True)
    for name in WINDOWS_RUNTIME_ROOT_FILES:
        source = staged_app / name
        if not source.is_file():
            raise BuildFailure("Windows runtime package", "Missing runtime asset", f"required Windows runtime file is missing: {name}")
        shutil.copy2(source, runtime_app / name)
    for name in WINDOWS_RUNTIME_TREES:
        source = staged_app / name
        if not source.is_dir():
            raise BuildFailure("Windows runtime package", "Missing runtime asset", f"required Windows runtime tree is missing: {name}")
        shutil.copytree(source, runtime_app / name, symlinks=False, copy_function=shutil.copy2)
    target_server = runtime_app / "bin" / "dash-go-showcase-server.exe"
    target_server.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(engine, target_server)
    return target_server


def write_windows_as_invoker_manifest(executable: Path) -> Path:
    manifest = executable.with_name(executable.name + ".manifest")
    manifest.write_text(WINDOWS_AS_INVOKER_MANIFEST, encoding="utf-8")
    return manifest


def is_allowed_windows_payload_path(relative: Path) -> bool:
    value = relative.as_posix()
    return value in WINDOWS_STAGE_REQUIRED_FILES or any(value.startswith(prefix) for prefix in WINDOWS_RUNTIME_PREFIXES)


def windows_payload_inventory(root: Path, *, exclude_manifest: bool) -> list[dict[str, int | str]]:
    rows: list[dict[str, int | str]] = []
    for path in sorted((candidate for candidate in root.rglob("*") if candidate.is_file()), key=lambda candidate: candidate.as_posix()):
        relative = path.relative_to(root).as_posix()
        if exclude_manifest and relative == WINDOWS_PAYLOAD_MANIFEST:
            continue
        rows.append({"path": relative, "sha256": sha256(path), "sizeBytes": path.stat().st_size})
    return rows


def validate_windows_runtime_payload(runtime_app: Path, phase_name: str) -> None:
    required = {
        *WINDOWS_RUNTIME_ROOT_FILES,
        "bin/dash-go-showcase-server.exe",
        "bin/dash-go-showcase-server.exe.manifest",
    }
    found_files: set[str] = set()
    for path in runtime_app.rglob("*"):
        relative = path.relative_to(runtime_app)
        value = relative.as_posix()
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise BuildFailure(phase_name, "Payload safety", f"Windows runtime payload contains unsupported filesystem entry: {value}")
        if path.is_file():
            found_files.add(value)
            if value not in required and not any(value.startswith(f"{name}/") for name in WINDOWS_RUNTIME_TREES):
                raise BuildFailure(phase_name, "Payload allowlist", f"Windows runtime payload contains unapproved file: {value}")
            if path.suffix.lower() in WINDOWS_DISALLOWED_SUFFIXES:
                raise BuildFailure(phase_name, "Payload allowlist", f"Windows runtime payload contains excluded development or script file: {value}")
    missing = sorted(required - found_files)
    if missing:
        raise BuildFailure(phase_name, "Payload allowlist", "Windows runtime payload is missing required files: " + ", ".join(missing))
    for tree in WINDOWS_RUNTIME_TREES:
        if not any(path.is_file() for path in (runtime_app / tree).rglob("*")):
            raise BuildFailure(phase_name, "Payload allowlist", f"Windows runtime payload tree is empty: {tree}")


def write_windows_payload_manifest(root: Path) -> Path:
    manifest = root / WINDOWS_PAYLOAD_MANIFEST
    write_json(manifest, {
        "schema": 1,
        "payloadLayout": WINDOWS_PAYLOAD_LAYOUT,
        "platform": "windows-amd64",
        "selfExcluded": True,
        "files": windows_payload_inventory(root, exclude_manifest=True),
    })
    return manifest


def validate_windows_stage_payload(root: Path, phase_name: str) -> None:
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        value = relative.as_posix()
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise BuildFailure(phase_name, "Payload safety", f"Windows stage contains unsupported filesystem entry: {value}")
        if path.is_file():
            if not is_allowed_windows_payload_path(relative):
                raise BuildFailure(phase_name, "Payload allowlist", f"Windows stage contains unapproved file: {value}")
            if path.suffix.lower() in WINDOWS_DISALLOWED_SUFFIXES:
                raise BuildFailure(phase_name, "Payload allowlist", f"Windows stage contains excluded development or script file: {value}")
    missing = [value for value in WINDOWS_STAGE_REQUIRED_FILES if not (root / value).is_file()]
    if missing:
        raise BuildFailure(phase_name, "Payload allowlist", "Windows stage is missing required files: " + ", ".join(missing))
    runtime_app = root / "runtime" / "app"
    validate_windows_runtime_payload(runtime_app, phase_name)
    executable_paths = sorted(path.relative_to(root).as_posix() for path in root.rglob("*.exe"))
    expected_executables = ["dash-go-showcase-studio.exe", "runtime/app/bin/dash-go-showcase-server.exe"]
    if executable_paths != expected_executables:
        raise BuildFailure(phase_name, "Payload allowlist", f"Windows stage executables must be exactly {expected_executables}, found {executable_paths}")
    for executable in expected_executables:
        manifest = root / f"{executable}.manifest"
        text = manifest.read_text(encoding="utf-8")
        if 'requestedExecutionLevel level="asInvoker" uiAccess="false"' not in text:
            raise BuildFailure(phase_name, "Windows manifest", f"Windows executable manifest is not explicit asInvoker/uiAccess=false: {manifest.relative_to(root)}")
    metadata = json.loads((root / "STUDIO_RUNTIME.json").read_text(encoding="utf-8"))
    if metadata.get("payloadLayout") != WINDOWS_PAYLOAD_LAYOUT or metadata.get("payloadManifest") != WINDOWS_PAYLOAD_MANIFEST:
        raise BuildFailure(phase_name, "Payload metadata", "STUDIO_RUNTIME.json does not identify the curated Windows payload")
    manifest = json.loads((root / WINDOWS_PAYLOAD_MANIFEST).read_text(encoding="utf-8"))
    if manifest.get("schema") != 1 or manifest.get("payloadLayout") != WINDOWS_PAYLOAD_LAYOUT or manifest.get("platform") != "windows-amd64" or manifest.get("selfExcluded") is not True:
        raise BuildFailure(phase_name, "Payload manifest", "INSTALLER_CONTENTS.json has an invalid curated Windows payload header")
    expected = windows_payload_inventory(root, exclude_manifest=True)
    if manifest.get("files") != expected:
        raise BuildFailure(phase_name, "Payload manifest", "INSTALLER_CONTENTS.json does not exactly describe the curated Windows stage")


def package_windows_stage(ctx: Context, staged_app: Path, host: Path, engine: Path) -> Path:
    root = ctx.work / "payload" / "windows"
    if root.exists():
        shutil.rmtree(root)
    runtime_app = root / "runtime" / "app"
    target_server = copy_windows_runtime_payload(staged_app, runtime_app, engine)
    target_host = root / "dash-go-showcase-studio.exe"
    root.mkdir(parents=True, exist_ok=True)
    shutil.copy2(host, target_host)
    write_windows_as_invoker_manifest(target_host)
    write_windows_as_invoker_manifest(target_server)
    windows_icon = ctx.source / "assets" / "branding" / "dash-go-showcase-studio.ico"
    if not windows_icon.is_file() or windows_icon.read_bytes()[:4] != b"\0\0\1\0":
        raise BuildFailure("Windows package", "Branding", "missing or invalid Windows Studio icon")
    icon_target = root / "assets" / "branding" / windows_icon.name
    icon_target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(windows_icon, icon_target)
    for name in ("NOTICE.md", "LICENSE", "DASH-GO-THIRD-PARTY-NOTICES.md", "WHAT-STUDIO-DOES-LOCALLY.txt"):
        source = ctx.source / name
        if not source.is_file():
            raise BuildFailure("Windows package", "Documentation", f"required public Windows package document is missing: {name}")
        shutil.copy2(source, root / name)
    write_json(root / "STUDIO_RUNTIME.json", {
        "schema": 1,
        "studioVersion": ctx.version,
        "releasePackageVersion": ctx.release_package_version,
        "dashGoVersion": ctx.dashgo_version,
        "fixtureSchema": ctx.manifest["fixtureSchema"],
        "scenarioCatalog": ctx.manifest["scenarioCatalog"],
        "platform": "windows-amd64",
        "payloadLayout": WINDOWS_PAYLOAD_LAYOUT,
        "payloadManifest": WINDOWS_PAYLOAD_MANIFEST,
        "builtAt": now_utc(),
    })
    write_windows_payload_manifest(root)
    if target_server.read_bytes()[:2] != b"MZ" or target_host.read_bytes()[:2] != b"MZ":
        raise BuildFailure("Windows package", "Architecture inspection", "Windows payload does not contain the required PE executables")
    if pe_subsystem(target_host) != 2:
        raise BuildFailure("Windows launcher inspection", "PE subsystem", "user-facing Studio launcher must use the Windows GUI subsystem")
    validate_windows_stage_payload(root, "Windows package")
    return root


def native_linux_package_root() -> Path:
    base = Path("/tmp").resolve()
    if str(base).startswith("/mnt/") or str(base) == "/mnt":
        raise BuildFailure("Linux package workspace", "Unsafe workspace", f"native package workspace resolves under Windows mount: {base}")
    root = Path(tempfile.mkdtemp(prefix="dash-go-showcase-deb-", dir=str(base))).resolve()
    root.chmod(0o755)
    return root


def normalize_deb_tree_permissions(root: Path, executable: set[Path]) -> None:
    for path in sorted((item for item in root.rglob("*") if item.is_dir()), key=lambda item: len(item.parts)):
        path.chmod(0o755)
    for path in sorted((item for item in root.rglob("*") if item.is_file()), key=lambda item: str(item)):
        path.chmod(0o755 if path.relative_to(root) in executable else 0o644)
    root.chmod(0o755)


def package_linux(ctx: Context, staged_app: Path, host: Path, engine: Path) -> Path:
    native = native_linux_package_root()
    try:
        root = native / "linux-root"
        app_root = root / "usr/lib/dash-go-showcase-studio"
        runtime_app = app_root / "runtime/app"
        copy_tree_clean(staged_app, runtime_app)
        remove_mutable_runtime_data(runtime_app, "Linux runtime package")
        check_payload_tree(runtime_app, "Linux runtime package")
        target_server = runtime_app / "bin/dash-go-showcase-server"
        target_server.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(engine, target_server)
        kiosk_binary = None
        if ctx.native_client is not None and ctx.native_client_policy is not None:
            policy = ctx.native_client_policy
            try:
                ctx.native_client["runtimeData"] = native_kiosk.stage_runtime_data(
                    staged_app, runtime_app / str(policy["runtimeDataPath"])
                )
            except NativeKioskError as exc:
                raise BuildFailure("Linux package", "Native client", str(exc)) from exc
            # Only the compiled client and its paint tables ship; the crate stays
            # in the staging tree where it was verified.
            shutil.rmtree(runtime_app / "kiosk", ignore_errors=True)
            kiosk_binary = runtime_app / "bin" / str(policy["binaryName"])
            kiosk_binary.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ctx.work / "binaries" / "linux" / str(policy["binaryName"]), kiosk_binary)
            kiosk_binary.chmod(0o755)
            selector = runtime_app / "bin" / "dashgo-kiosk"
            selector.write_text(
                "#!/bin/sh\n"
                "# dashgo-kiosk selector for this package's Linux architecture.\n"
                "exec \"$(cd \"$(dirname \"$0\")\" && pwd)\""
                f"/{policy['binaryName']} \"$@\"\n",
                encoding="utf-8",
            )
            selector.chmod(0o755)
            check_payload_tree(runtime_app, "Linux runtime package")
            if sha256(kiosk_binary) != str(ctx.native_client["binary"]["sha256"]):
                raise BuildFailure("Linux package", "Native client", "the packaged kiosk binary is not the binary that was verified")
        shutil.copy2(host, app_root / "dash-go-showcase-studio")
        for name in ("NOTICE.md", "LICENSE", "DASH-GO-THIRD-PARTY-NOTICES.md"):
            shutil.copy2(ctx.source / name, app_root / name)
        write_json(app_root / "STUDIO_RUNTIME.json", {"schema": 1, "studioVersion": ctx.version, "releasePackageVersion": ctx.release_package_version, "dashGoVersion": ctx.dashgo_version, "fixtureSchema": ctx.manifest["fixtureSchema"], "scenarioCatalog": ctx.manifest["scenarioCatalog"], "platform": "linux-amd64", "builtAt": now_utc()})
        bin_dir = root / "usr/bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        (bin_dir / "dash-go-showcase-studio").write_text("#!/bin/sh\nexec /usr/lib/dash-go-showcase-studio/dash-go-showcase-studio \"$@\"\n", encoding="utf-8")
        shutil.copy2(ctx.source / "packaging/linux/dash-go-showcase-studio-uninstall", bin_dir / "dash-go-showcase-studio-uninstall")
        desktop = root / "usr/share/applications/dash-go-showcase-studio.desktop"
        desktop.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ctx.source / "packaging/linux/dash-go-showcase-studio.desktop", desktop)

        linux_icons = ctx.source / "assets" / "branding" / "linux" / "hicolor"
        if not linux_icons.is_dir():
            raise BuildFailure("Linux package", "Branding", "missing Linux Studio hicolor icon tree")
        shutil.copytree(linux_icons, root / "usr/share/icons/hicolor", dirs_exist_ok=True, copy_function=shutil.copy2)
        packaged_svg = root / "usr/share/icons/hicolor/scalable/apps/dash-go-showcase-studio.svg"
        packaged_png = root / "usr/share/icons/hicolor/48x48/apps/dash-go-showcase-studio.png"
        if not packaged_svg.is_file() or not packaged_png.is_file():
            raise BuildFailure("Linux package", "Branding", "Linux Studio icon files were not staged")
        docs = root / "usr/share/doc/dash-go-showcase-studio"
        docs.mkdir(parents=True, exist_ok=True)
        (docs / "README.Debian").write_text("Full removal: dash-go-showcase-studio-uninstall --purge\n", encoding="utf-8")
        control = root / "DEBIAN/control"
        control.parent.mkdir(parents=True, exist_ok=True)
        control.write_text("Package: dash-go-showcase-studio\n" f"Version: {ctx.release_package_version}\n" "Section: misc\nPriority: optional\nArchitecture: amd64\n" "Maintainer: DashDashGoApp <opensource@dash-go.invalid>\n" "Description: Dash-Go Showcase Studio\n A local, disposable Dash-Go product showcase with generic fixtures.\n", encoding="utf-8")
        executable = {Path("usr/lib/dash-go-showcase-studio/dash-go-showcase-studio"), Path("usr/lib/dash-go-showcase-studio/runtime/app/bin/dash-go-showcase-server"), Path("usr/bin/dash-go-showcase-studio"), Path("usr/bin/dash-go-showcase-studio-uninstall")}
        if kiosk_binary is not None:
            executable.add(Path("usr/lib/dash-go-showcase-studio") / kiosk_binary.relative_to(root))
            executable.add(Path("usr/lib/dash-go-showcase-studio/runtime/app/bin/dashgo-kiosk"))
        normalize_deb_tree_permissions(root, executable)
        if stat.S_IMODE((root / "DEBIAN").stat().st_mode) != 0o755:
            raise BuildFailure("Build Linux deb", "Package permissions", "DEBIAN control directory must be 0755")
        deb = native / f"Dash-Go_Showcase_Studio_{ctx.release_package_version}_Linux_amd64.deb"
        run(ctx, "Build Linux deb", ["dpkg-deb", "--build", "--root-owner-group", str(root), str(deb)], cwd=native, timeout=600)
        run(ctx, "Inspect Linux deb metadata", ["dpkg-deb", "--info", str(deb)], cwd=native, timeout=120)
        contents = run(ctx, "Inspect Linux deb contents", ["dpkg-deb", "--contents", str(deb)], cwd=native, timeout=120)
        if "dash-go-showcase-studio-uninstall" not in contents:
            raise BuildFailure("Build Linux deb", "Package contents", "Linux package omitted full-removal wrapper")
        for icon in ("usr/share/icons/hicolor/48x48/apps/dash-go-showcase-studio.png", "usr/share/icons/hicolor/scalable/apps/dash-go-showcase-studio.svg"):
            if icon not in contents:
                raise BuildFailure("Build Linux deb", "Package contents", f"Linux package omitted required Studio icon: {icon}")
        if kiosk_binary is not None and ctx.native_client_policy is not None:
            for relative in (
                f"usr/lib/dash-go-showcase-studio/runtime/app/bin/{ctx.native_client_policy['binaryName']}",
                "usr/lib/dash-go-showcase-studio/runtime/app/bin/dashgo-kiosk",
                "usr/lib/dash-go-showcase-studio/runtime/app/kiosk-data/visual/styles_1024x600.json",
            ):
                if relative not in contents:
                    raise BuildFailure("Build Linux deb", "Package contents", f"Linux package omitted the native client payload: {relative}")
        output = ctx.work / "artifacts" / deb.name
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(deb, output)
        if sha256(deb) != sha256(output):
            raise BuildFailure("Build Linux deb", "Integrity", "Linux package SHA-256 changed during native-workspace export")
        return output
    finally:
        shutil.rmtree(native, ignore_errors=True)


def linux_package_smoke(ctx: Context, deb: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="dash-go-showcase-deb-smoke-", dir="/tmp") as raw:
        root = Path(raw)
        result = subprocess.run(["dpkg-deb", "--fsys-tarfile", str(deb)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
        if result.returncode:
            raise BuildFailure("Linux package full-removal smoke", "Package extraction", safe_text(result.stderr.decode("utf-8", "replace"), 2000))
        with tarfile.open(fileobj=io.BytesIO(result.stdout), mode="r:") as tar:
            for member in tar.getmembers():
                name = member.name.replace("\\", "/")
                if name.startswith("/") or name.startswith("../") or "/../" in name or member.issym() or member.islnk():
                    raise BuildFailure("Linux package full-removal smoke", "Package extraction", f"unsafe Debian payload member: {member.name}")
            tar.extractall(root)
        host = root / "usr/lib/dash-go-showcase-studio/dash-go-showcase-studio"
        wrapper = root / "usr/bin/dash-go-showcase-studio-uninstall"
        need_file(host, "extracted Linux Studio host", "Linux package full-removal smoke")
        need_file(wrapper, "extracted Linux full-removal wrapper", "Linux package full-removal smoke")
        state = root / "private-state"
        run(ctx, "Linux package self-test", [str(host), "--action", "self-test", "--scenario", str(ctx.manifest["defaultScenario"]), "--state-root", str(state)], cwd=host.parent, timeout=180)
        required_state = (
            state / "logs",
            state / "scenario",
            state / "scenario" / "data",
            state / "scenario" / "home",
            state / "scenario" / "SHOWCASE_RUNTIME.json",
            state / "scenario" / "data" / "config" / "config.local.js",
        )
        if not all(path.exists() for path in required_state):
            raise BuildFailure("Linux package full-removal smoke", "State setup", "Linux package self-test did not create the required r2 private scenario state")
        if (state / "workspace").exists():
            raise BuildFailure("Linux package full-removal smoke", "State safety", "Linux package self-test recreated the retired private executable workspace")
        assert_private_state_has_no_unapproved_executables_or_scripts(state, "Linux package full-removal smoke")
        run(ctx, "Linux package state purge", [str(host), "--action", "purge", "--state-root", str(state), "--confirm-purge", "PURGE SHOWCASE STUDIO"], cwd=host.parent, timeout=120)
        if state.exists():
            raise BuildFailure("Linux package full-removal smoke", "State cleanup", f"Linux package state purge left private state behind: {state}")


def prove_native_client(ctx: Context, app: Path, engine: Path) -> dict:
    """Run the packaged native client headlessly and against the staged Showcase server.

    Two tiers, both with no DISPLAY: the client paints from its packaged paint
    tables and native boot splash, and it reads the live scenario through its own
    data client while the Stage-prepared Showcase server is up. A defect in
    either tier fails the candidate — Studio does not report a native-client
    Dash-Go release it never exercised.
    """
    assert ctx.native_client is not None and ctx.native_client_policy is not None
    policy = ctx.native_client_policy
    phase_name = "Native client proof"
    data_root = ctx.work / "smoke" / "runtime-state" / "scenario" / "data"
    manifest = data_root / "showcase-manifest.json"
    if not manifest.is_file():
        raise BuildFailure(phase_name, "Native client", "the Stage runtime self-test did not leave a seeded scenario manifest to prove against")
    matrix = load_runtime_contract_matrix(SOURCE_ROOT)

    root = ctx.work / "native-client-proof"
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    try:
        runtime_data = native_kiosk.stage_runtime_data(app, root / str(policy["runtimeDataPath"]))
    except NativeKioskError as exc:
        raise BuildFailure(phase_name, "Native client", str(exc)) from exc
    ctx.native_client["runtimeData"] = runtime_data

    binary = root / str(policy["binaryName"])
    shutil.copy2(ctx.work / "binaries" / "linux" / str(policy["binaryName"]), binary)
    binary.chmod(0o755)
    fixtures = root / str(policy["runtimeDataPath"]) / "visual"

    try:
        headless = native_kiosk.run_headless_shots(
            binary, policy, fixtures=fixtures, out_dir=root / "frames"
        )
        status_page = native_kiosk.run_status_page(binary, policy, root / "splash.png")
    except NativeKioskError as exc:
        raise BuildFailure(phase_name, "Native client", str(exc)) from exc

    port = native_kiosk.choose_loopback_port()
    base_url = f"http://127.0.0.1:{port}"
    log_path = ctx.logs / "native-client-server.log"
    env = {**planned_env(ctx), "DASH_CONTROL_PORT": str(port), **native_kiosk.scenario_environment(matrix, data_root)}
    scenario = None
    status = None
    with log_path.open("w", encoding="utf-8") as log:
        server = subprocess.Popen([str(engine)], cwd=app, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            status = native_kiosk.wait_for_readiness(base_url, matrix)
            defects = native_kiosk.scenario_defects(status, matrix)
            if defects:
                raise BuildFailure(phase_name, "Native client", "the Showcase server did not report native readiness: " + "; ".join(defects))
            scenario = native_kiosk.prove_scenario(
                binary,
                policy,
                base_url=base_url,
                port=port,
                matrix=matrix,
                fixtures=fixtures,
                out_dir=root / "connected",
            )
        except NativeKioskError as exc:
            raise BuildFailure(phase_name, "Native client", str(exc)) from exc
        finally:
            server.terminate()
            try:
                server.wait(timeout=30)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=30)

    client = {**ctx.native_client["binary"], "runtimeData": runtime_data}
    proof = native_kiosk.build_proof(
        dashgo_version=ctx.dashgo_version,
        client=client,
        headless=headless,
        status_page=status_page,
        scenario=scenario,
        policy=policy,
    )
    proof["showcaseStatus"] = {
        "profile": (status or {}).get("profile"),
        "cacheRebuilt": bool(((status or {}).get("cache") or {}).get("rebuilt")),
        "problems": (status or {}).get("problems"),
    }
    defects = native_kiosk.validate_proof(proof, dashgo_version=ctx.dashgo_version)
    if defects:
        raise BuildFailure(phase_name, "Native client", "native client proof is incomplete: " + "; ".join(defects))
    if proof["result"] != "PASS":
        raise BuildFailure(phase_name, "Native client", "native client proof failed: " + "; ".join(proof["defects"][:4]))
    native_kiosk.write_proof(ctx.work / "native-client-proof.json", proof)
    ctx.native_client["proof"] = {
        "path": "native-client-proof.json",
        "sha256": sha256(ctx.work / "native-client-proof.json"),
        "result": proof["result"],
        "headlessFrames": proof["headless"]["frames"],
        "sceneItems": proof["headless"]["sceneItems"],
        "connectedFrames": (scenario or {}).get("frames", 0),
        "dataProbeSources": ((scenario or {}).get("dataProbe") or {}).get("sourceCount", 0),
    }
    print(
        "Native client proof: PASS "
        f"(headless frames={proof['headless']['frames']} items={proof['headless']['sceneItems']} "
        f"connected frames={(scenario or {}).get('frames', 0)} "
        f"sources={((scenario or {}).get('dataProbe') or {}).get('sourceCount', 0)})"
    )
    return proof


def write_failure(ctx: Context, failure: BuildFailure | Exception) -> None:
    phase_name = failure.phase if isinstance(failure, BuildFailure) else "Unhandled builder error"
    kind = failure.kind if isinstance(failure, BuildFailure) else "Unhandled exception"
    log = failure.log if isinstance(failure, BuildFailure) else None
    exit_code = failure.exit_code if isinstance(failure, BuildFailure) else None
    message = safe_text(str(failure), 5000)
    payload = {"schema": 1, "result": "FAIL", "buildID": ctx.build_id, "studioVersion": ctx.version, "releasePackageVersion": ctx.release_package_version, "dashGoBaseline": ctx.dashgo_version, "targets": list(ctx.targets), "failedPhase": phase_name, "failureKind": kind, "exitCode": exit_code, "message": message, "events": str(ctx.events_path), "log": str(log) if log else "", "diagnostics": str(ctx.work), "performance": ctx.plan.as_json(), "timings": ctx.timings, "finishedAt": now_utc()}
    write_json(ctx.work / "failure.json", payload)
    write_json(ctx.work / "timing.json", {
        "schema": 1,
        "performance": ctx.plan.as_json(),
        "phases": ctx.timings,
        "totalDurationMs": round((time.monotonic() - ctx.started) * 1000),
        "result": "FAIL",
    })
    report = ["DASH-GO SHOWCASE STUDIO PACKAGE CANDIDATE FAILURE REPORT", "Schema: 1", "Result: FAIL", f"Build ID: {ctx.build_id}", f"Studio version: {ctx.version}", f"Release package version: {ctx.release_package_version}", f"Dash-Go baseline: {ctx.dashgo_version}", f"Targets: {', '.join(ctx.targets)}", f"Performance profile: {ctx.plan.effective}", f"Failed phase: {phase_name}", f"Failure kind: {kind}", f"Exit code: {exit_code if exit_code is not None else 'n/a'}", "", "Observed:", message, "", "Evidence:", f"- events: {ctx.events_path}"]
    if log:
        report.append(f"- detailed log: {log}")
    report += [f"- diagnostics: {ctx.work}", "", "Next safe action:", "- Do not rerun with a force or bypass switch.", "- Correct the named source, toolchain, fixture, package, or installer issue.", "- Rebuild in a new transaction; no output artifact was published by this run."]
    (ctx.work / "failure-report.txt").write_text("\n".join(report) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--kit", type=Path, default=None, help="Optional Builder provenance root; defaults to --source for CI.")
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--go", required=True)
    parser.add_argument("--node", default="node")
    parser.add_argument("--cargo", default="cargo", help="Rust cargo used to build the candidate's native kiosk client.")
    parser.add_argument("--targets", default="windows", type=parse_targets)
    parser.add_argument("--performance", choices=("auto", "safe", "desktop", "max"), default="auto")
    parser.add_argument("--trace", action="store_true")
    args = parser.parse_args()
    source = args.source.resolve()
    kit = (args.kit if args.kit is not None else source).resolve()
    work = args.work.resolve()
    prepare_work_directory(work)
    try:
        manifest = json.loads((source / "studio.manifest.json").read_text(encoding="utf-8"))
    except Exception as exc:
        raise SystemExit(f"BUILD INVOCATION ERROR: cannot read {source / 'studio.manifest.json'}: {exc}")
    plan = resolve_plan(args.performance)
    ctx = Context(source=source, kit=kit, work=work, go=args.go, node=args.node, cargo=args.cargo, targets=args.targets, trace=args.trace, manifest=manifest, events_path=work / "events.jsonl", logs=work / "logs", started=time.monotonic(), build_id=work.name, plan=plan)
    ctx.logs.mkdir(parents=True, exist_ok=True)
    write_json(work / "performance.json", plan.as_json())
    write_json(work / "run.json", {"schema": 1, "buildID": ctx.build_id, "startedAt": now_utc(), "source": str(source), "kit": str(kit), "targets": list(ctx.targets), "performance": plan.as_json(), "status": "running"})
    print(f"Performance profile: requested={plan.requested}, effective={plan.effective}; CPUs={plan.visible_cpus}, RAM={plan.visible_memory_mib} MiB; cross workers={plan.cross_workers}")
    try:
        with phase(ctx, 1, "Validate source contract and manifest"):
            validate_manifest(ctx)
            run(ctx, "Studio source validation", [sys.executable, "tools/validate_studio_source.py", "--root", str(source)], cwd=source, timeout=120)
            run(ctx, "Studio runtime-contract matrix validation", [sys.executable, "tools/validate_studio_runtime_contract_matrix.py", "--root", str(source)], cwd=source, timeout=120)
            run(ctx, "Studio branding asset validation", [sys.executable, "tools/validate_studio_branding.py", "--root", str(source)], cwd=source, timeout=120)
            source_privacy_sanity(ctx)
        with phase(ctx, 2, "Verify tools and pinned Go compiler"):
            need_file(Path(ctx.go), "selected Go compiler", "")
            if "go1.26.5" not in run(ctx, "Go compiler verification", [ctx.go, "version"], cwd=source, timeout=120):
                raise BuildFailure("", "Toolchain", "selected Go compiler is not 1.26.5")
            run(ctx, "Node verification", [ctx.node, "--version"], cwd=source, timeout=120)
            if "linux" in ctx.targets:
                run(ctx, "dpkg-deb verification", ["dpkg-deb", "--version"], cwd=source, timeout=120)
            if native_kiosk.native_client_required(ctx.dashgo_version):
                if ctx.native_client_policy is None:
                    raise BuildFailure("", "Native client", "native client build policy did not pass manifest validation")
                try:
                    rust = native_kiosk.rust_toolchain_report(ctx.cargo)
                    native_kiosk.assert_pinned_toolchain(rust, ctx.native_client_policy)
                except NativeKioskError as exc:
                    raise BuildFailure("", "Native client toolchain", str(exc)) from exc
                print("   Native client toolchain: " + "; ".join(f"{name}: {line}" for name, line in sorted(rust.items())))
        with phase(ctx, 3, "Extract and select the pinned Dash-Go Showcase runtime"):
            archive = source / str(ctx.manifest["dashGoSourceArchive"])
            if sha256(archive) != str(ctx.manifest["dashGoSourceSha256"]):
                raise BuildFailure("", "Input integrity", "pinned Dash-Go source archive SHA-256 mismatch")
            extract = work / "staging"
            safe_extract(archive, extract, ctx.dashgo_root, "Extract Dash-Go source")
            app = extract / ctx.dashgo_root / "app"
            need_file(app / "go.mod", "Dash-Go module", "")
            compatibility_report = work / "showcase-compatibility-report.json"
            native_contract_selection = native_showcase_contract(app)
            native_contract = None
            native_contract_matrix = None
            if native_contract_selection is not None:
                native_contract, native_contract_matrix = native_contract_selection
                ctx.showcase_runtime_mode = "native-contract"
                verify_native_showcase_runtime_contract(app, native_contract, native_contract_matrix)
                declaration = app / str(native_contract_matrix["nativeContract"]["declarationPath"])
                ctx.native_runtime_plan = native_runtime_plan_evidence(
                    native_contract,
                    native_contract_matrix,
                    matrix_sha256=sha256(matrix_path(SOURCE_ROOT)),
                    declaration_sha256=sha256(declaration),
                )
                write_json(compatibility_report, {
                    "schema": 4,
                    "result": "PASS",
                    "mode": "native-contract",
                    "contract": native_contract_name(native_contract_matrix),
                    "dashGoVersion": ctx.dashgo_version,
                    "legacyAdaptersApplied": False,
                    "nativeRuntimePlan": ctx.native_runtime_plan,
                })
                print(f"PASS: selected native Dash-Go Showcase contract for {ctx.dashgo_version}")
                run(
                    ctx,
                    "Install Studio-owned native presentation, safety, and session-calendar extensions",
                    [
                        sys.executable,
                        str(source / "tools/install_showcase_native_extensions.py"),
                        "--app", str(app),
                        "--gofmt", str(Path(ctx.go).with_name("gofmt")),
                    ],
                    cwd=source,
                    timeout=240,
                )
            else:
                ctx.showcase_runtime_mode = "legacy-bridge"
                run(
                    ctx,
                    "Apply Dash-Go Showcase compatibility profile",
                    [
                        sys.executable,
                        str(source / "tools/apply_dashgo_compatibility.py"),
                        "--source-root", str(source),
                        "--app", str(app),
                        "--source-archive", str(archive),
                        "--source-sha256", str(ctx.manifest["dashGoSourceSha256"]),
                        "--gofmt", str(Path(ctx.go).with_name("gofmt")),
                        "--report", str(compatibility_report),
                    ],
                    cwd=source,
                    timeout=120,
                )
                verify_showcase_overlay_formatting(ctx, app)
            select_native_client(ctx, app)
        with phase(ctx, 4, "Generate and validate browser assets"):
            asset_generator = [
                sys.executable,
                str(source / "tools/generate_dashgo_assets.py"),
                "--app",
                str(app),
                "--go",
                ctx.go,
            ]
            run(ctx, "Generate Dash-Go browser assets", asset_generator, cwd=source, timeout=600)
            run(ctx, "Verify Dash-Go browser assets", [*asset_generator, "--verify"], cwd=source, timeout=600)
            js_syntax_checks(ctx, app)
            showcase_tour_guard_view_contract(ctx, app, native_contract, native_contract_matrix)
        with phase(ctx, 5, "Test Studio host and fixture contracts"):
            run(ctx, "Studio host tests", [ctx.go, "test", "-count=1", "-p", str(ctx.plan.test_p), "./..."], cwd=source, env=go_test_network_env(ctx), timeout=900)
        with phase(ctx, 6, "Validate patched Dash-Go runtime"):
            run(ctx, "Dash-Go module verification", [ctx.go, "mod", "verify"], cwd=app, timeout=600)
            gofmt = str(Path(ctx.go).with_name("gofmt"))
            files = [str(path) for path in sorted(app.rglob("*.go")) if "vendor" not in path.parts]
            formatted = run(ctx, "Dash-Go formatting verification", [gofmt, "-l", *files], cwd=app, env=planned_env(ctx), timeout=600)
            bad = [line.strip() for line in formatted.splitlines() if line.strip() and not line.startswith("$")]
            if bad:
                raise BuildFailure("Dash-Go formatting verification", "Formatting", "gofmt would change staged Go files: " + ", ".join(bad[:20]))
            run(ctx, "Dash-Go vet", [ctx.go, "vet", "-p", str(ctx.plan.test_p), "./..."], cwd=app, env=planned_env(ctx), timeout=1500)
            print("   Go tests: outbound HTTP(S) blocked by a loopback proxy sink; localhost remains available")
            run(ctx, "Dash-Go tests", [ctx.go, "test", "-count=1", "-p", str(ctx.plan.test_p), "./..."], cwd=app, env=go_test_network_env(ctx), timeout=2400)
            run(ctx, "Dash-Go race tests", [ctx.go, "test", "-race", "-count=1", "-p", str(min(ctx.plan.test_p, 16)), "./..."], cwd=app, env=go_test_network_env(ctx), timeout=3000)
        with phase(ctx, 7, "Build target runtimes in bounded parallel"):
            binaries = work / "binaries"
            built_map: dict[str, dict[str, Path]] = {}
            jobs: list[tuple[str, str, Path]] = []
            for target in ctx.targets:
                suffix = ".exe" if target == "windows" else ""
                directory = binaries / target
                directory.mkdir(parents=True, exist_ok=True)
                built_map[target] = {
                    "engine": directory / f"dash-go-showcase-server{suffix}",
                    "host": directory / f"dash-go-showcase-studio{suffix}",
                }
                jobs.extend(((target, "engine", built_map[target]["engine"]), (target, "host", built_map[target]["host"])))
            def build_unit(item: tuple[str, str, Path]) -> None:
                target, kind, output = item
                if kind == "engine":
                    build_engine(ctx, app, target, output)
                else:
                    build_host(ctx, target, output, gui=(target == "windows"))
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(ctx.plan.cross_workers, len(jobs))) as pool:
                for future in [pool.submit(build_unit, item) for item in jobs]:
                    future.result()
            linux_entry = built_map.get("linux")
            linux_engine = linux_entry["engine"] if linux_entry else None
            linux_host = linux_entry["host"] if linux_entry else None
            if ctx.native_client is not None:
                build_native_client(ctx, app)
            if linux_engine:
                run(
                    ctx,
                    "Verify generated assets with Linux runtime",
                    [str(linux_engine), "--verify-generated-assets"],
                    cwd=app,
                    env={
                        **planned_env(ctx),
                        "DASHGO_SHOWCASE": "1",
                        "DASHGO_HOME": str(work / "runtime-home"),
                        "DASHGO_SHOWCASE_DATA_ROOT": str(work / "runtime-data"),
                    },
                    timeout=600,
                )
        with phase(ctx, 8, "Assemble target packages"):
            futures: dict[str, concurrent.futures.Future[Path]] = {}
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(2, ctx.plan.cross_workers)) as pool:
                if "windows" in ctx.targets:
                    windows_entry = built_map["windows"]
                    futures["windows"] = pool.submit(package_windows_stage, ctx, app, windows_entry["host"], windows_entry["engine"])
                if "linux" in ctx.targets:
                    linux_entry = built_map["linux"]
                    futures["linux"] = pool.submit(package_linux, ctx, app, linux_entry["host"], linux_entry["engine"])
                windows_stage = futures["windows"].result() if "windows" in futures else None
                linux_deb = futures["linux"].result() if "linux" in futures else None
        with phase(ctx, 9, "Run Showcase package self-tests and removal smoke"):
            if linux_deb:
                linux_package_smoke(ctx, linux_deb)
            if linux_host and linux_engine:
                root = work / "smoke/linux-runtime"
                copy_tree_clean(app, root / "runtime/app")
                remove_mutable_runtime_data(root / "runtime/app", "Runtime self-test")
                target = root / "runtime/app/bin/dash-go-showcase-server"
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(linux_engine, target)
                target.chmod(0o755)
                shutil.copy2(linux_host, root / "dash-go-showcase-studio")
                (root / "dash-go-showcase-studio").chmod(0o755)
                run(ctx, "Showcase runtime self-test", [str(root / "dash-go-showcase-studio"), "--action", "self-test", "--scenario", str(ctx.manifest["defaultScenario"]), "--state-root", str(work / "smoke/runtime-state")], cwd=root, timeout=180)
            if ctx.native_client is not None:
                if not linux_engine:
                    raise BuildFailure("Native client proof", "Native client", "the native client proof requires the Linux Showcase server binary")
                prove_native_client(ctx, app, linux_engine)
        write_json(work / "timing.json", {"schema": 1, "performance": plan.as_json(), "phases": ctx.timings, "totalDurationMs": round((time.monotonic() - ctx.started) * 1000)})
        summary = {"schema": 1, "result": "PASS", "buildID": ctx.build_id, "studioVersion": ctx.version, "releasePackageVersion": ctx.release_package_version, "dashGoVersion": ctx.dashgo_version, "showcaseRuntimeMode": ctx.showcase_runtime_mode, "nativeRuntimePlan": ctx.native_runtime_plan, "nativeClient": ctx.native_client, "targets": list(ctx.targets), "windowsStage": str(windows_stage) if windows_stage else "", "linuxDeb": str(linux_deb) if linux_deb else "", "events": str(ctx.events_path), "work": str(ctx.work), "performance": plan.as_json(), "timing": str(work / "timing.json"), "finishedAt": now_utc()}
        write_json(work / "summary.json", summary)
        run_state = json.loads((work / "run.json").read_text(encoding="utf-8"))
        run_state.update({"status": "passed", "finishedAt": now_utc()})
        write_json(work / "run.json", run_state)
        print("== BUILD STAGING PASS")
        return 0
    except Exception as exc:
        failure = exc if isinstance(exc, BuildFailure) else BuildFailure("Unhandled builder error", "Unhandled exception", "".join(traceback.format_exception_only(type(exc), exc)).strip())
        write_failure(ctx, failure)
        state = json.loads((work / "run.json").read_text(encoding="utf-8"))
        state.update({"status": "failed", "finishedAt": now_utc()})
        write_json(work / "run.json", state)
        print((work / "failure-report.txt").read_text(encoding="utf-8"), file=sys.stderr)
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
