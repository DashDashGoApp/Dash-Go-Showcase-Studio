#!/usr/bin/env python3
"""Regression tests for the Dash-Go 2.0.0 native client contract and proof.

These run on every Studio lane. They do not build or run the kiosk: they pin the
contract Studio enforces (what a candidate must carry, what the proof must say,
and which Stage paths fail closed) so a lane change cannot quietly drop the
native client from a 2.0.0 candidate.
"""
from __future__ import annotations

import importlib.util
import json
import struct
import sys
import tempfile
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import native_kiosk  # noqa: E402 - Studio source is this script's own root

POLICY = {
    "cratePath": "app/kiosk",
    "rustToolchain": "1.100.0",
    "cargoTarget": "x86_64-unknown-linux-musl",
    "binaryName": "dashgo-kiosk-linux-amd64",
    "runtimeDataPath": "kiosk-data",
    "proof": {
        "mode": "offscreen-shots",
        "viewport": "1024x600",
        "seconds": 3.0,
        "minimumFrames": 2,
        "minimumSceneItems": 50,
        "minimumPngBytes": 2048,
    },
}

SHOTS_SAMPLE = """SCENE source=live 1024x600 table from 1024x600 (/tmp/kiosk-data/visual/styles_1024x600.json) vp=1024x600
LAYERS startup n=2 bytes=8842368 (8635 KiB of 28672 KiB budget, hard max 40960 KiB) dims=[(705, 2208), (1048, 624)]
SHOT /tmp/frames/frame-000-t172ms.png frames=1 rects=1
SCENE build #1 92.41ms items=241 regions=["calendar", "agenda"] clock=true
SHOT /tmp/frames/frame-001-t1000ms.png frames=2 rects=1
SHOT /tmp/frames/frame-002-t2001ms.png frames=3 rects=1
RUN scene=live 1024x600 table from 1024x600 (/tmp/kiosk-data/visual/styles_1024x600.json)
RUN build ms last=92.41 avg=92.41 max=92.41 builds=1 rebuilds=1
RUN frames=3 clock_ticks=2 minute_passes=2 elapsed=2054ms present_only=0
RUN data loads=0 errors=0 kept=0 first=?ms
"""

PROBE_SAMPLE = """weather\tok\t72F
calendar\tok\t7 calendars
messages\tok\t12
aqi\tERR\ttimeout
"""


def fail(message: str) -> None:
    raise AssertionError(message)


def expect_error(callback, label: str, contains: str = "") -> None:
    try:
        callback()
    except native_kiosk.NativeKioskError as exc:
        if contains and contains not in str(exc):
            fail(f"{label} raised the wrong error: {exc}")
        return
    fail(f"{label} was accepted but must fail closed")


def load_stage_package():
    spec = importlib.util.spec_from_file_location("studio_stage_package_native_client_test", ROOT / "ci/stage-package.py")
    if spec is None or spec.loader is None:
        fail("could not load ci/stage-package.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def load_proof_validator():
    spec = importlib.util.spec_from_file_location(
        "studio_native_client_proof_validator_test", ROOT / "tools/validate_studio_native_client_proof.py"
    )
    if spec is None or spec.loader is None:
        fail("could not load tools/validate_studio_native_client_proof.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #
def write_crate(app: Path, *, channel: str = "1.100.0", main: str | None = None, launcher: str | None = None) -> None:
    crate = app / "kiosk"
    (crate / "src").mkdir(parents=True, exist_ok=True)
    (crate / "fixtures" / "visual").mkdir(parents=True, exist_ok=True)
    (crate / "fixtures" / "themes").mkdir(parents=True, exist_ok=True)
    (crate / "Cargo.toml").write_text('[package]\nname = "dashgo-kiosk"\nversion = "0.0.0"\n', encoding="utf-8")
    (crate / "Cargo.lock").write_text("version = 4\n", encoding="utf-8")
    (crate / "rust-toolchain.toml").write_text(
        "[toolchain]\n"
        f'channel = "{channel}"\n'
        'components = ["rustfmt", "clippy"]\n'
        "targets = [\n"
        '  "aarch64-unknown-linux-musl",\n'
        '  "x86_64-unknown-linux-musl",\n'
        "]\n",
        encoding="utf-8",
    )
    (crate / "src" / "main.rs").write_text(
        main
        or (
            "fn main() {\n"
            '    match "x" {\n'
            '        Some("shots") => {}\n'
            '        Some("data-probe") => {}\n'
            '        _ => eprintln!("usage: --scene-name"),\n'
            "    }\n"
            "}\n"
        ),
        encoding="utf-8",
    )
    (crate / "fixtures" / "visual" / "styles_1024x600.json").write_text("{}\n", encoding="utf-8")
    (crate / "fixtures" / "visual" / "styles_1920x1080.json").write_text("{}\n", encoding="utf-8")
    (crate / "fixtures" / "themes" / "basic_palette.json").write_text("{}\n", encoding="utf-8")
    (crate / "fixtures" / "themes" / "slots_1024x600.json").write_text("{}\n", encoding="utf-8")
    (crate / "fixtures" / "themes" / "slots_1920x1080.json").write_text("{}\n", encoding="utf-8")
    (app / "kiosk.sh").write_text(
        launcher
        or 'KIOSK_NATIVE_DATA="$DASH/kiosk-data"\nexport DASHGO_KIOSK_FIXTURES="kiosk-data/visual"\nBIN="$BIN_DIR/dashgo-kiosk"\n',
        encoding="utf-8",
    )


def minimal_elf(*, machine: int = 62, interpreter: bool = False) -> bytes:
    ident = b"\x7fELF" + bytes([2, 1, 1]) + b"\x00" * 9
    # One PT_LOAD (static-pie) plus, when asked, a PT_INTERP that marks the image
    # as needing a dynamic loader.
    headers = [struct.pack("<IIQQQQQQ", 1, 0, 0, 0, 0, 0, 0, 0)]
    if interpreter:
        headers.append(struct.pack("<IIQQQQQQ", 3, 0, 0, 0, 0, 0, 0, 0))
    header = ident + struct.pack("<HHIQQQIHHHHHH", 3, machine, 1, 0, 64, 0, 0, 64, 56, len(headers), 0, 0, 0)
    return header + b"".join(headers)


def sample_proof(version: str = "2.0.0") -> dict:
    return {
        "schema": 1,
        "purpose": native_kiosk.PROOF_PURPOSE,
        "dashGoVersion": version,
        "result": "PASS",
        "client": {
            "binaryName": "dashgo-kiosk-linux-amd64",
            "binarySha256": "a" * 64,
            "elf": {"machine": "x86_64", "interpreter": False, "type": "static-pie", "stripped": True},
            "rustToolchain": "1.100.0",
            "cargoTarget": "x86_64-unknown-linux-musl",
            "runtimeData": {"sha256": "b" * 64, "fileCount": 5, "styleTables": ["styles_1024x600.json"]},
        },
        "headless": {"frames": 3, "sceneItems": 241, "pngs": ["frame-000-t1ms.png"], "pngBytes": [23094]},
        "statusPage": {"scene": "splash", "exitCode": 0, "pngBytes": 13936},
        "scenario": {"frames": 4, "dataProbe": {"sourceCount": 7, "errors": [], "exitCode": 0}},
        "defects": [],
    }


def write_candidate(root: Path, *, version: str, native: bool) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    provenance = {
        "schema": 3,
        "purpose": "draft prepublication package candidate only",
        "candidateOrigin": "dashgo-draft-prepublish-release",
        "dashGoVersion": version,
        "releasePackageVersion": version,
        "nativeClient": None,
        "artifacts": {},
    }
    if native:
        proof = sample_proof(version)
        proof_path = root / "native-client-proof.json"
        proof_path.write_text(json.dumps(proof, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        digest = native_kiosk.file_sha256(proof_path)
        provenance["nativeClientContract"] = "dashgo-kiosk-native-client/v1"
        provenance["nativeClient"] = {
            "binaryName": "dashgo-kiosk-linux-amd64",
            "binarySha256": "a" * 64,
            "elf": {"machine": "x86_64", "interpreter": False, "type": "static-pie", "stripped": True},
            "rustToolchain": "1.100.0",
            "cargoTarget": "x86_64-unknown-linux-musl",
            "runtimeData": {"sha256": "b" * 64, "fileCount": 5},
            "proof": {"path": "native-client-proof.json", "sha256": digest, "result": "PASS"},
        }
    (root / "candidate-provenance.json").write_text(json.dumps(provenance, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return root


class StubContext:
    """The subset of Stage's Context the native-client selection reads."""

    def __init__(self, *, version: str, targets=("windows", "linux"), manifest=None, policy=None):
        self.dashgo_version = version
        self.targets = targets
        self.manifest = manifest if manifest is not None else {}
        self.native_client_policy = policy
        self.native_client = None

    @property
    def release_package_version(self) -> str:
        return str(self.manifest.get("releasePackageVersion", "2.0.0-test.1"))


# --------------------------------------------------------------------------- #
# Contract
# --------------------------------------------------------------------------- #
def test_versions_and_policy() -> None:
    assert not native_kiosk.native_client_required("1.5.2")
    assert not native_kiosk.native_client_required("1.5.9-beta.2")
    assert native_kiosk.native_client_required("2.0.0")
    assert native_kiosk.native_client_required("2.0.1-beta.3")
    try:
        native_kiosk.native_client_required("latest")
    except native_kiosk.NativeKioskError:
        pass
    else:
        fail("a non-release Dash-Go version must not be accepted")

    manifest = json.loads((ROOT / "studio.manifest.json").read_text(encoding="utf-8"))
    policy = native_kiosk.load_policy(manifest)
    assert policy["cargoTarget"].endswith("-unknown-linux-musl")
    assert policy["proof"]["mode"] == "offscreen-shots"
    assert policy["binaryName"] == "dashgo-kiosk-linux-amd64"

    for mutate, label in (
        (lambda row: row.pop("nativeClient"), "missing nativeClient block"),
        (lambda row: row["nativeClient"].update(rustToolchain="stable"), "non-exact Rust channel"),
        (lambda row: row["nativeClient"].update(cargoTarget="x86_64-unknown-linux-gnu"), "non-musl target"),
        (lambda row: row["nativeClient"].update(binaryName="dashgo-kiosk"), "binary without an arch suffix"),
        (lambda row: row["nativeClient"]["proof"].update(mode="x11-show"), "non-headless proof mode"),
        (lambda row: row["nativeClient"]["proof"].update(minimumFrames=0), "zero-frame proof"),
    ):
        candidate = json.loads(json.dumps(manifest))
        mutate(candidate)
        expect_error(lambda candidate=candidate: native_kiosk.load_policy(candidate), label)


def test_staged_source_verification() -> None:
    with tempfile.TemporaryDirectory(prefix="studio-native-kiosk-") as raw:
        app = Path(raw) / "app"
        write_crate(app)
        evidence = native_kiosk.verify_staged_client(app, POLICY)
        assert evidence["package"] == "dashgo-kiosk"
        assert evidence["styleTables"] == ["styles_1024x600.json", "styles_1920x1080.json"]
        assert native_kiosk.crate_present(app)

        write_crate(app, channel="1.99.0")
        expect_error(lambda: native_kiosk.verify_staged_client(app, POLICY), "unpinned Rust channel", "Rust 1.99.0")

        write_crate(app, main="fn main() {}\n")
        expect_error(lambda: native_kiosk.verify_staged_client(app, POLICY), "kiosk without headless commands", "shots")

        write_crate(app, launcher='BIN="$BIN_DIR/dashgo-kiosk"\n')
        expect_error(lambda: native_kiosk.verify_staged_client(app, POLICY), "launcher without kiosk-data", "kiosk-data")

        write_crate(app)
        (app / "kiosk/fixtures/themes/slots_1024x600.json").unlink()
        expect_error(lambda: native_kiosk.verify_staged_client(app, POLICY), "paint table without theme slots", "slots_1024x600.json")


def test_suffixed_style_table_shares_base_theme_slots() -> None:
    with tempfile.TemporaryDirectory(prefix="studio-native-kiosk-lite-") as raw:
        app = Path(raw) / "app"
        write_crate(app)
        (app / "kiosk/fixtures/visual/styles_1920x1080_lite.json").write_text("{}\n", encoding="utf-8")
        evidence = native_kiosk.verify_staged_client(app, POLICY)
        assert evidence["styleTables"] == [
            "styles_1024x600.json",
            "styles_1920x1080.json",
            "styles_1920x1080_lite.json",
        ]
        target = Path(raw) / "payload" / "kiosk-data"
        staged = native_kiosk.stage_runtime_data(app, target)
        assert staged["fileCount"] == 6, staged
        assert sorted(p.name for p in (target / "themes").iterdir()) == [
            "basic_palette.json",
            "slots_1024x600.json",
            "slots_1920x1080.json",
        ], "the lite table shares slots_1920x1080.json and must not duplicate it"


def test_runtime_data_staging() -> None:
    with tempfile.TemporaryDirectory(prefix="studio-native-kiosk-data-") as raw:
        app = Path(raw) / "app"
        write_crate(app)
        (app / "kiosk/fixtures/themes/check_thanksgiving_1024x600.json").write_text("{}" * 100, encoding="utf-8")
        target = Path(raw) / "payload" / "kiosk-data"
        evidence = native_kiosk.stage_runtime_data(app, target)
        assert evidence["fileCount"] == 5, evidence
        assert sorted(p.name for p in (target / "themes").iterdir()) == [
            "basic_palette.json",
            "slots_1024x600.json",
            "slots_1920x1080.json",
        ]
        assert not (target / "themes" / "check_thanksgiving_1024x600.json").exists(), "capture fixtures must not ship"
        assert len(evidence["sha256"]) == 64
        again = native_kiosk.stage_runtime_data(app, target)
        assert again["sha256"] == evidence["sha256"], "kiosk-data digest must be reproducible"


def test_elf_identity() -> None:
    with tempfile.TemporaryDirectory(prefix="studio-native-kiosk-elf-") as raw:
        static = Path(raw) / "dashgo-kiosk-linux-amd64"
        static.write_bytes(minimal_elf())
        details = native_kiosk.elf_details(static)
        assert details["machine"] == "x86_64" and details["interpreter"] is False, details
        identity = native_kiosk.verify_binary_identity(static, POLICY)
        assert len(identity["sha256"]) == 64

        dynamic = Path(raw) / "dynamic"
        dynamic.write_bytes(minimal_elf(interpreter=True))
        expect_error(
            lambda: native_kiosk.verify_binary_identity(dynamic, POLICY),
            "dynamically linked kiosk",
            "dynamic loader",
        )

        wrong_arch = Path(raw) / "wrong"
        wrong_arch.write_bytes(minimal_elf(machine=183))
        expect_error(
            lambda: native_kiosk.verify_binary_identity(wrong_arch, POLICY),
            "kiosk for the wrong architecture",
            "aarch64",
        )

        expect_error(lambda: native_kiosk.elf_details(ROOT / "studio.manifest.json"), "non-ELF binary", "ELF")


def test_proof_parsing_and_defects() -> None:
    parsed = native_kiosk.parse_shots_report(SHOTS_SAMPLE)
    assert parsed["frames"] == 3, parsed
    assert parsed["sceneItems"] == 241, parsed
    assert len(parsed["pngs"]) == 3, parsed
    assert parsed["scene"].startswith("live 1024x600"), parsed

    evidence = {
        "command": "shots",
        "exitCode": 0,
        "frames": 3,
        "sceneItems": 241,
        "scene": "live 1024x600 table",
        "pngs": ["a.png", "b.png"],
        "pngBytes": [23094, 23094],
    }
    assert native_kiosk.headless_defects(evidence, POLICY) == []
    for mutate, label in (
        (lambda row: row.update(exitCode=1), "kiosk exit failure"),
        (lambda row: row.update(scene="empty frame"), "empty scene"),
        (lambda row: row.update(frames=0), "no frames"),
        (lambda row: row.update(sceneItems=0), "empty scene build"),
        (lambda row: row.update(pngBytes=[10, 10]), "implausibly small frame"),
    ):
        broken = dict(evidence)
        mutate(broken)
        assert native_kiosk.headless_defects(broken, POLICY), f"{label} must be a defect"

    probe = native_kiosk.parse_data_probe(PROBE_SAMPLE)
    assert len(probe["sources"]) == 3 and probe["sources"][0]["source"] == "weather", probe
    assert probe["errors"] and probe["errors"][0]["source"] == "aqi", probe


def test_scenario_readiness() -> None:
    matrix = json.loads((ROOT / "internal/studiohost/dashgo_runtime_contract_matrix.json").read_text(encoding="utf-8"))
    ready = {"profile": "showcase", "cache": {"rebuilt": True, "events": 9, "writebackCandidates": 4}, "problems": []}
    assert native_kiosk.scenario_defects(ready, matrix) == []
    for mutate, label in (
        (lambda row: row.update(profile="default"), "wrong profile"),
        (lambda row: row.update(cache={"rebuilt": False}), "unrebuilt cache"),
        (lambda row: row.update(cache={"rebuilt": True, "events": 9, "writebackCandidates": 1}), "too few candidates"),
        (lambda row: row.update(problems=["calendar parse failure"]), "server problems"),
    ):
        broken = json.loads(json.dumps(ready))
        mutate(broken)
        assert native_kiosk.scenario_defects(broken, matrix), f"{label} must be a defect"

    environment = native_kiosk.scenario_environment(matrix, Path("/state/scenario/data"))
    assert environment["DASHGO_RUNTIME_PROFILE"] == "showcase"
    assert environment["DASHGO_SHOWCASE_MANIFEST"].endswith("showcase-manifest.json")
    assert environment["DASHGO_DATA_ROOT"] == "/state/scenario/data"



class LoopbackShowcase:
    """A tiny stand-in for the Showcase server's readiness endpoints."""

    def __init__(self, status: dict, *, ready: bool = True, status_code: int = 200):
        payload = json.dumps(status).encode("utf-8")
        ready_flag = ready

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - http.server API
                if self.path == "/api/ready":
                    code = 200 if ready_flag else 503
                    body = b"ok" if ready_flag else b"starting"
                elif self.path == "/api/showcase/status":
                    code, body = status_code, payload
                else:
                    code, body = 404, b"not found"
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):  # keep the test output clean
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def test_readiness_probe() -> None:
    matrix = json.loads((ROOT / "internal/studiohost/dashgo_runtime_contract_matrix.json").read_text(encoding="utf-8"))
    status = {"profile": "showcase", "cache": {"rebuilt": True, "events": 12, "writebackCandidates": 4}, "problems": []}
    with LoopbackShowcase(status) as base_url:
        observed = native_kiosk.wait_for_readiness(base_url, matrix, attempts=20, delay=0.05)
    assert observed["profile"] == "showcase", observed
    assert native_kiosk.scenario_defects(observed, matrix) == [], observed

    with LoopbackShowcase(status, ready=False) as base_url:
        try:
            native_kiosk.wait_for_readiness(base_url, matrix, attempts=4, delay=0.05)
        except native_kiosk.NativeKioskError as exc:
            assert "never became ready" in str(exc), str(exc)
        else:
            fail("an unready Showcase server must not pass the readiness probe")


def test_proof_document_validation() -> None:
    proof = sample_proof()
    assert native_kiosk.validate_proof(proof, dashgo_version="2.0.0") == []
    assert native_kiosk.validate_proof(sample_proof("2.0.1"), dashgo_version="2.0.0"), "version mismatch must be a defect"

    broken = json.loads(json.dumps(proof))
    broken["client"]["elf"]["interpreter"] = True
    assert native_kiosk.validate_proof(broken, dashgo_version="2.0.0"), "dynamically linked proof must be rejected"

    broken = json.loads(json.dumps(proof))
    broken["scenario"] = None
    assert native_kiosk.validate_proof(broken, dashgo_version="2.0.0"), "proof without a connected run must be rejected"

    broken = json.loads(json.dumps(proof))
    broken["defects"] = ["no frames"]
    assert native_kiosk.validate_proof(broken, dashgo_version="2.0.0"), "a proof carrying defects must be rejected"


# --------------------------------------------------------------------------- #
# Stage and lane integration
# --------------------------------------------------------------------------- #
def test_stage_native_client_selection() -> None:
    stage = load_stage_package()
    with tempfile.TemporaryDirectory(prefix="studio-native-kiosk-stage-") as raw:
        app = Path(raw) / "app"
        app.mkdir()

        legacy = StubContext(version="1.5.2", policy=POLICY)
        stage.select_native_client(legacy, app)
        assert legacy.native_client is None, "a pre-2.0.0 source must stay browser-only"

        modern = StubContext(version="2.0.0", policy=POLICY)
        try:
            stage.select_native_client(modern, app)
        except stage.BuildFailure as exc:
            assert exc.kind == "Native client" and "app/kiosk" in str(exc), (exc.kind, str(exc))
        else:
            fail("a 2.0.0 candidate without app/kiosk must fail closed")

        windows_only = StubContext(version="2.0.0", targets=("windows",), policy=POLICY)
        write_crate(app)
        try:
            stage.select_native_client(windows_only, app)
        except stage.BuildFailure as exc:
            assert "Windows-only" in str(exc), str(exc)
        else:
            fail("a Windows-only stage must not claim a native client proof")

        no_policy = StubContext(version="2.0.0", policy=None)
        try:
            stage.select_native_client(no_policy, app)
        except stage.BuildFailure as exc:
            assert "nativeClient policy" in str(exc), str(exc)
        else:
            fail("a kiosk-bearing candidate without a Studio policy must fail closed")

        good = StubContext(version="2.0.0", policy=POLICY)
        stage.select_native_client(good, app)
        assert good.native_client is not None and good.native_client["source"]["package"] == "dashgo-kiosk"


def test_stage_manifest_requires_policy_for_2_0() -> None:
    stage = load_stage_package()
    legacy_manifest = json.loads((ROOT / "studio.manifest.json").read_text(encoding="utf-8"))
    legacy_manifest.pop("nativeClient")

    legacy_ctx = types.SimpleNamespace(
        manifest=legacy_manifest,
        dashgo_version="1.5.2",
        release_package_version="1.5.2",
        native_client_policy=None,
    )
    stage.validate_manifest(legacy_ctx)
    assert legacy_ctx.native_client_policy is None, "pre-2.0.0 baselines keep no native client policy"

    modern_manifest = json.loads((ROOT / "studio.manifest.json").read_text(encoding="utf-8"))
    modern_manifest.update({"dashGoVersion": "2.0.0", "dashGoSourceArchive": "engine/Dash-Go_2.0.0_source.tar.gz"})
    stripped = json.loads(json.dumps(modern_manifest))
    stripped.pop("nativeClient")

    modern_ctx = types.SimpleNamespace(
        manifest=stripped,
        dashgo_version="2.0.0",
        release_package_version="2.0.0",
        native_client_policy=None,
    )
    try:
        stage.validate_manifest(modern_ctx)
    except stage.BuildFailure as exc:
        assert exc.kind == "Native client", (exc.kind, str(exc))
    else:
        fail("validate_manifest must refuse a 2.0.0 candidate with no nativeClient policy")

    declared_ctx = types.SimpleNamespace(
        manifest=modern_manifest,
        dashgo_version="2.0.0",
        release_package_version="2.0.0",
        native_client_policy=None,
    )
    stage.validate_manifest(declared_ctx)
    assert declared_ctx.native_client_policy is not None, "a 2.0.0 candidate keeps its nativeClient policy"


def test_windows_lane_proof_validator() -> None:
    validator = load_proof_validator()
    with tempfile.TemporaryDirectory(prefix="studio-native-kiosk-proof-") as raw:
        base = Path(raw)
        native = write_candidate(base / "native", version="2.0.0", native=True)
        message = validator.validate(native, "2.0.0")
        assert message.startswith("PASS: native client dashgo-kiosk-linux-amd64"), message

        legacy = write_candidate(base / "legacy", version="1.5.2", native=False)
        assert validator.validate(legacy, "1.5.2").startswith("PASS:"), "pre-2.0.0 candidates need no kiosk proof"

        unproven = write_candidate(base / "unproven", version="2.0.0", native=False)
        try:
            validator.validate(unproven, "2.0.0")
        except validator.ProofError as exc:
            assert "no nativeClient evidence" in str(exc), str(exc)
        else:
            fail("a 2.0.0 candidate with no kiosk proof must be rejected on the Windows lane")

        tampered = write_candidate(base / "tampered", version="2.0.0", native=True)
        (tampered / "native-client-proof.json").write_text(
            (tampered / "native-client-proof.json").read_text(encoding="utf-8").replace('"PASS"', '"FAIL"'),
            encoding="utf-8",
        )
        try:
            validator.validate(tampered, "2.0.0")
        except validator.ProofError as exc:
            assert "do not match candidate provenance" in str(exc), str(exc)
        else:
            fail("a modified proof document must not validate")

        drifted = write_candidate(base / "drifted", version="2.0.0", native=True)
        provenance = json.loads((drifted / "candidate-provenance.json").read_text(encoding="utf-8"))
        provenance["nativeClient"]["runtimeData"]["sha256"] = "c" * 64
        (drifted / "candidate-provenance.json").write_text(json.dumps(provenance), encoding="utf-8")
        try:
            validator.validate(drifted, "2.0.0")
        except validator.ProofError as exc:
            assert "kiosk-data" in str(exc), str(exc)
        else:
            fail("a proof that does not describe the packaged kiosk-data must be rejected")


def main() -> int:
    test_versions_and_policy()
    test_staged_source_verification()
    test_runtime_data_staging()
    test_elf_identity()
    test_proof_parsing_and_defects()
    test_scenario_readiness()
    test_proof_document_validation()
    test_readiness_probe()
    test_stage_native_client_selection()
    test_stage_manifest_requires_policy_for_2_0()
    test_windows_lane_proof_validator()
    print("PASS: native client contract, staging, proof, and lane validation")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
