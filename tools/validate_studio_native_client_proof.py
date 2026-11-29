#!/usr/bin/env python3
"""Validate a candidate's native-client proof on a lane that cannot run the kiosk.

`dashgo-kiosk` is an X11/Linux client. The Windows installer lanes never execute
it, so their proof is identity plus evidence: the proof document produced by the
Linux Stage lane must describe the exact kiosk binary and `kiosk-data` tree the
candidate provenance names, for the exact Dash-Go version being packaged, and it
must report a passing headless run. A candidate at or above Dash-Go 2.0.0 with
no such proof fails here rather than shipping an unproven native client.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import native_kiosk  # noqa: E402 - Studio source is this script's own root


class ProofError(RuntimeError):
    pass


def read_json(path: Path, label: str) -> object:
    if not path.is_file():
        raise ProofError(f"{label} is missing: {path.name}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ProofError(f"{label} is not valid JSON: {exc}") from exc


def validate(candidate: Path, version: str | None) -> str:
    provenance = read_json(candidate / "candidate-provenance.json", "candidate provenance")
    if not isinstance(provenance, dict):
        raise ProofError("candidate provenance must be a JSON object")
    provenance_version = str(provenance.get("dashGoVersion") or "")
    if version is None:
        version = provenance_version
    if provenance_version != version:
        raise ProofError(f"candidate provenance is for Dash-Go {provenance_version or '<none>'}; expected {version}")
    if native_kiosk.numeric_version(version) is None:
        raise ProofError(f"candidate provenance Dash-Go version {version!r} is not a release version")

    required = native_kiosk.native_client_required(version)
    client = provenance.get("nativeClient")
    if client is None:
        if required:
            raise ProofError(
                f"Dash-Go {version} candidate has no nativeClient evidence; "
                "the native client must be built and proven before packaging"
            )
        proof_present = (candidate / "native-client-proof.json").exists()
        if proof_present:
            raise ProofError("candidate carries a native client proof but its provenance declares none")
        return f"PASS: Dash-Go {version} candidate predates the native client; no kiosk proof required"

    if not isinstance(client, dict):
        raise ProofError("candidate provenance nativeClient evidence must be a JSON object")
    if provenance.get("nativeClientContract") != "dashgo-kiosk-native-client/v1":
        raise ProofError("candidate provenance does not declare the native client contract")
    proof_row = client.get("proof")
    if not isinstance(proof_row, dict):
        raise ProofError("candidate provenance nativeClient evidence has no proof record")
    if proof_row.get("path") != "native-client-proof.json":
        raise ProofError("candidate provenance nativeClient proof path must be native-client-proof.json")
    proof_path = candidate / "native-client-proof.json"
    proof = read_json(proof_path, "native client proof")
    expected_sha = str(proof_row.get("sha256") or "").lower()
    actual_sha = native_kiosk.file_sha256(proof_path)
    if expected_sha != actual_sha:
        raise ProofError("native client proof bytes do not match candidate provenance")

    defects = native_kiosk.validate_proof(proof, dashgo_version=version)
    if defects:
        raise ProofError("native client proof failed validation: " + "; ".join(defects))

    assert isinstance(proof, dict)
    if proof["client"]["binarySha256"] != str(client.get("binarySha256") or "").lower():
        raise ProofError("native client proof does not describe the kiosk binary named by provenance")
    if proof["client"]["binaryName"] != client.get("binaryName"):
        raise ProofError("native client proof names a different kiosk binary than provenance")
    runtime_data = client.get("runtimeData")
    if not isinstance(runtime_data, dict):
        raise ProofError("candidate provenance nativeClient evidence has no kiosk-data record")
    if proof["client"]["runtimeData"].get("sha256") != runtime_data.get("sha256"):
        raise ProofError("native client proof does not describe the kiosk-data tree named by provenance")
    if not int(proof["headless"].get("frames") or 0) >= 1:
        raise ProofError("native client proof records no headless frames")
    scenario = proof.get("scenario")
    if not isinstance(scenario, dict):
        raise ProofError("native client proof records no connected scenario run")
    if int(((scenario.get("dataProbe") or {}).get("sourceCount")) or 0) < 1:
        raise ProofError("native client proof records no dashboard sources read from the Showcase server")
    return (
        f"PASS: native client {proof['client']['binaryName']} proven for Dash-Go {version} "
        f"(headless frames={proof['headless']['frames']}, sources="
        f"{((scenario.get('dataProbe') or {}).get('sourceCount'))})"
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True, help="Studio source root (for the pinned manifest).")
    parser.add_argument("--candidate", type=Path, required=True, help="Extracted Studio candidate artifact directory.")
    parser.add_argument("--expected-version", default="", help="Dash-Go version being packaged; defaults to the manifest pin.")
    args = parser.parse_args()
    root = args.root.resolve()
    manifest = read_json(root / "studio.manifest.json", "studio.manifest.json")
    if not isinstance(manifest, dict):
        raise ProofError("studio.manifest.json must be a JSON object")
    try:
        native_kiosk.load_policy(manifest)
    except native_kiosk.NativeKioskError as exc:
        raise ProofError(f"this Studio source cannot validate a native client candidate: {exc}") from exc
    version = args.expected_version.strip() or None
    if version is not None and native_kiosk.numeric_version(version) is None:
        raise ProofError(f"Dash-Go version {version!r} is not a release version")
    # A lane that is not dispatched a version proves the candidate's own pinned
    # identity; the artifact digest and draft-release checks in the same job bind
    # it to the release being packaged.
    print(validate(args.candidate.resolve(), version))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ProofError as exc:
        raise SystemExit(f"NATIVE CLIENT PROOF ERROR: {exc}")
