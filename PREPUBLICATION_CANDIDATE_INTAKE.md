# Studio Draft-Prepublication Candidate Intake

`studio-prepublish-candidate.yml` is the private, pre-publication Linux staging lane for a future Dash-Go stable release. It is deliberately separate from the historic post-publication Stage Candidate workflow.

## Required repository secret

Configure `DASHGO_RELEASE_READ_TOKEN` in the **Dash-Go Showcase Studio** repository before dispatching this workflow. It must be a least-privilege credential that can read the **DashDashGoApp/Dash-Go** repository and its draft release assets. The workflow rejects an empty secret before it requests the Dash-Go API.

## Required immutable inputs

The publisher must obtain and pass these values from one specific Dash-Go draft release, without recomputing or substituting values during the Studio run:

- Exact 40-character Studio source commit pinned by the Publisher. The workflow verifies that both `GITHUB_SHA` and checked-out `HEAD` equal it before reading Dash-Go.
- Draft release numeric ID.
- `vX.Y.Z` release tag and the exact tag-resolved commit.
- Draft source asset numeric ID and its SHA-256 digest.
- Draft `SHA256SUMS` asset numeric ID.
- A unique dispatch nonce.
- `release_package_version` exactly equal to `X.Y.Z`.

The materializer re-reads the draft release by its numeric ID, proves that it is draft, unpublished, non-prerelease, and mutable, validates both asset IDs and SHA-256 digests, downloads the API assets with the read token, validates `SHA256SUMS`, validates the source tarball release contract, and then stages the Studio package.

## Output and limit

A successful run uploads a short-retention `studio-prepublication-candidate-<studio-commit>` artifact with prepublication provenance schema `3` and purpose `draft prepublication package candidate only`. This workflow neither publishes the Dash-Go draft nor creates a Studio tag, release, or public package.

## Native client (Dash-Go 2.0.0 and later)

A candidate at or above Dash-Go `2.0.0` must carry the Rust native client
(`dashgo-kiosk`) and prove it; the lane fails closed otherwise. The Linux stage lane:

- installs the crate's pinned Rust toolchain (`1.100.0`, static `musl` targets) and
  builds `dashgo-kiosk` for `x86_64-unknown-linux-musl` with `--locked`;
- stages the client's paint tables into `kiosk-data/` and packages
  `runtime/app/bin/dashgo-kiosk-linux-amd64` plus a `bin/dashgo-kiosk` selector in
  the Debian package;
- runs the client's own headless modes with no `DISPLAY` — `shots` over the packaged
  paint tables, `--scene-name splash --png` for the launcher's boot page — and then
  starts the staged Showcase server and re-runs `shots` with `--port` and the
  client's `data-probe` against the live scenario;
- writes `native-client-proof.json` (schema 1) into the candidate artifact and a
  `nativeClient` block into `candidate-provenance.json`, naming the kiosk binary
  SHA-256, its ELF identity, the `kiosk-data` tree digest, and the frame/source
  counts actually observed.

The Windows installer lane never runs the kiosk — it is an X11 Linux client — so it
validates that proof instead: `tools/validate_studio_native_client_proof.py` requires
the proof to describe exactly the binary and `kiosk-data` tree the provenance names,
for the exact Dash-Go version, and rejects a `2.0.0` candidate with no native client
evidence. The kiosk is not part of the curated Windows payload.

See `docs/STUDIO_2.0.0_AUDIT.md` for what each lane can and cannot prove.
