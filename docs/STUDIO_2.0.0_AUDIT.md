# Studio 2.0.0 Native Client Audit

Read-only audit of Dash-Go Showcase Studio at `d4cb7f0` (branch `studio-2.0.0-native`)
against Dash-Go `2.0.0` (`app/kiosk`, the Rust `dashgo-kiosk` client) at `2b117e1`.
Line numbers refer to those two commits. Every claim below was checked against the
checkout on this machine, not against release notes.

Plan rule S1: *candidates must exercise the native client; stable is blocked until
Studio can.* The question this audit answers is what Studio assumes that 2.0.0
breaks, and what "exercise the native client" can honestly mean on a Linux build
lane and on a Windows build lane.

## 1. What Studio renders today

Studio does not render Dash-Go itself. Its host binary (`internal/studiohost`)
starts one packaged Go server on loopback and drives a private Chromium-family
browser window beside it:

- `internal/studiohost/runtime.go:270` `startRuntime` → `runtimeServer` (`:285`),
  `DASH_CONTROL_PORT`, then the native activation environment from the plan.
- `internal/studiohost/browser.go:153` looks for `chromium`,
  `chromium-browser`, `google-chrome`, or `microsoft-edge`; `:180` fails closed
  when none is installed.
- Presentation is browser-only: Showcase View drives CDP
  (`Emulation.setDeviceMetricsOverride`, `Browser.setWindowBounds`) from
  `browser.go`.

So a Studio session today is *the web rescue runtime plus Studio's own extension*,
never the 2.0.0 kiosk. Nothing in the host can start an X11 client, and on Windows
it could not: `dashgo-kiosk` is an X11/Linux binary.

## 2. Studio assumptions that pin 1.5.x

| # | Assumption | Where | Effect on a 2.0.0 candidate |
|---|------------|-------|------------------------------|
| A1 | Pinned baseline 1.5.2 | `studio.manifest.json:4-5`, `CURRENT_STATE.md:4`, `NOTICE.md:3` | A checked-in baseline, not a limit: the stable/draft intake rewrites `dashGoVersion`/`dashGoSourceArchive`. Only the *manual* path stays 1.5.2. |
| A2 | Legacy bridge window `1.5.7 <= v < 1.6.0` | `tools/dashgo_compatibility.json:9-10`, `tools/validate_studio_source.py:427-432`, `PORTABLE_RUNTIME_OVERLAY.md:5`, matrix `legacy.bridge-window` | Correct and irrelevant: 2.0.0 declares `release/showcase-contract.json`, so Stage takes the native branch (`ci/stage-package.py:407`, `973-1008`) and never invents a provider source. |
| A3 | Go toolchain exactly 1.26.5 | `ci/stage-package.py:385`, workflows `go-version: '1.26.5'` | Unchanged for 2.0.0 (`app/go.mod`). |
| A4 | Packaged runtime trees are only `base`, `release`, `ui` | `ci/stage-package.py:43`, `:60`, `:640-695` | The Windows payload allowlist has no notion of `kiosk/` or `kiosk-data/`. **Deliberate**: those are Linux-only assets. |
| A5 | The only buildable entrypoint is `cmd/dashboard-control-server` | `ci/stage-package.py:626` `build_engine`, matrix `native.source-entrypoint` | No step builds `app/kiosk`. A 2.0.0 candidate therefore ships the Go server and the frozen `ui/`, and no native client at all. |
| A6 | Linux package payload is host + server + `runtime/app` | `ci/stage-package.py:806-865` (executables at `:844`) | No kiosk binary, no `kiosk-data/**`, so the packaged runtime cannot satisfy `kiosk_native_present` even if a user pointed `kiosk.sh` at it. |
| A7 | Candidate self-test is `--action self-test` + purge | `ci/stage-package.py:867-900`, `internal/studiohost/app.go:174` | Proves the *server* and the scenario state, never the client. This is the gap S1 names. |
| A8 | Runtime contract is a browser contract | `tools/showcase_runtime_contract.py:13` (`EXPECTED_CATEGORIES` has `browser-url`, no client category), matrix `native.browser-routes` (`dashgo_runtime_contract_matrix.json:274-279`), `validate_browser_routes` (`:42-55` requires `/`-prefixed routes for every contract-owned row) | The machine-readable inventory has no way to express "the client must paint". A kiosk requirement cannot be added to the matrix without a new category, which the validator rejects — so the native client is proved in Stage instead. |
| A9 | Version string in diagnostics | `internal/studiohost/controller.go:126` `"dashGoVersion": "1.5.2 feature baseline"` | Cosmetic drift: the value is a fixed literal, not the staged version. Harmless for 2.0.0 (Studio reports the packaged `VERSION` elsewhere). |

Nothing above blocks a 2.0.0 candidate *intake*. What blocks S1 is A5-A8: no lane
builds the kiosk and no check ever runs it.

## 3. What the Publisher handshake checks

`Publish-DashGoRelease.ps1` (read-only here) treats the Studio prepublication Lane as
an opaque proof of a *pinned Studio commit*:

- `:3550-3567` downloads artifact `studio-prepublication-candidate-<studio commit>`.
- `:3578-3605` requires `candidate-provenance.json` schema `3`, purpose
  `draft prepublication package candidate only`, origin
  `dashgo-draft-prepublish-release`, the exact Studio commit, the exact Dash-Go
  draft version/asset IDs/digests, and the exact dispatch nonce.
- `:3605-3610` requires `releasePackageVersion` to equal the Dash-Go version.
- `:3615-3634` requires exactly one `*.deb` and exactly one `windows-stage.tar.gz`
  in the artifact, the deb named
  `Dash-Go_Showcase_Studio_<version>_Linux_amd64.deb`, and
  **`artifacts` to contain exactly those two digests**.
- `:3636-3652` re-hashes both payloads and compares.
- `:3669-3734` does the same for `studio-windows-prepublish-package-candidate-*`
  and requires the installer named for the same version.

Consequences for this change:

1. The provenance `artifacts` map must stay exactly two entries. The native-client
   proof therefore rides as a separate top-level `nativeClient` key plus a
   `native-client-proof.json` file inside the same artifact directory (the
   Publisher's file discovery is a `*.deb` filter and a fixed archive name, so an
   extra JSON file is invisible to it).
2. Provenance schema stays `3`; the new fields are additive.
3. Every Publisher-visible name, digest, nonce, and version rule is untouched, so
   the Publisher needs no change to accept a 2.0.0 Studio candidate.

## 4. What the 2.0.0 client can actually prove offscreen

The kiosk already ships everything a build lane needs — this was the decisive
finding, because it means no Dash-Go change is required for S1:

| Fact | Evidence |
|------|----------|
| An offscreen frame loop exists and is documented as "no X" | `app/kiosk/src/kiosk/offscreen.rs:1`, `run_shots` `:18`; invoked by `main.rs:58` (`shots`). |
| It paints a real scene from the packaged paint tables | verified on this machine: `SCENE build #1 92.41ms items=241`, `RUN frames=3`, three 1024×600 PNGs, `DISPLAY` unset. |
| It can drive its live data client | `main.rs:54` `data-probe --port <n>`, which loads the dashboard sources through `data::load_dashboard`. |
| The launcher's boot splash renders headlessly | `main.rs:199-245` (`--scene-name splash --png FILE` documented as "no `$DISPLAY`"). |
| Runtime data is a fixed, small set | `app/kiosk.sh:40,206-207` (`kiosk-data/visual` for `DASHGO_KIOSK_FIXTURES`, `ui/fonts` for fonts); `kiosk/scene.rs:63,231` names `styles_<W>x<H>.json` and `themes/slots_<W>x<H>.json` + `basic_palette.json`. |
| Native presence is a decidable rule | `app/bin/dashboard-kiosk-lib.sh:240` `kiosk_native_present`. |

So "exercise the native client" on the Linux lane means: build `dashgo-kiosk` as
static musl with the crate's pinned 1.100.0, package the paint tables, run the
client's own `shots` against them, render its boot splash, then start the staged
Showcase server and let the client's `data-probe` and connected `shots` read the
live scenario. All of that happens with no display server, so a failure is a real
client failure rather than a headless-shell artefact.

### The Windows lane

The kiosk speaks X11 (`x11rb`) and is a Linux ELF; it cannot run on a Windows
runner, and shipping a display server or WSL into the installer lane would be a
new runtime dependency for a client Studio does not present with. The Windows lane
therefore proves *identity and evidence*, not execution:

- it consumes the same artifact the Publisher does, so it sees
  `candidate-provenance.json` and `native-client-proof.json`;
- it re-derives that the proof names the exact kiosk binary and `kiosk-data`
  digest the candidate packages, for the exact Dash-Go version;
- it refuses a `>= 2.0.0` candidate whose provenance declares no native client.

That is the strongest honest claim available on that lane, and it is stated as
such in `PREPUBLICATION_CANDIDATE_INTAKE.md`.

## 5. Gaps left open (not fixed here)

1. **Checked-in baseline is still 1.5.2.** Re-pinning `engine/Dash-Go_*_source.tar.gz`
   and `studio.manifest.json` to 2.0.0 is a separate, deliberate change
   (`tools/refresh_dashgo_baseline.py`); candidates do not need it because the
   intake rewrites the pin in a disposable worktree.
2. **Studio never presents the kiosk to a user.** Studio's session stays the
   browser tour. Adopting the native client as a *presentation* runtime needs an
   X11 session, a display manager story, and a Windows answer that does not exist
   in 2.0.0; it is out of scope for S1, which asks only that the candidate be
   exercised.
3. **`ui/**` anchor risk.** Stage installs the Studio-owned presentation extension
   onto the staged source with exact anchors
   (`ci/stage-package.py:467-597`). The 2.0.0 `ui/**` is the frozen rescue runtime,
   so the anchors hold today; the first 2.0.x that edits them will fail Stage
   closed, which is the intended behaviour.
4. **Builder-side packaging** (outside Studio): the four-asset release must ship
   `bin/dashgo-kiosk-linux-<arch>`, `kiosk-data/**`, and exclude
   `app/kiosk/target/` from the source archive. Recorded in
   `app/kiosk/docs/Dash-Go_2.0.0_R1_Install_Migration_Audit.md:314-333`.
5. **GitHub-only proof.** The Linux lane's real run (Rust install, cargo build,
   server start, connected client run) can only be executed on GitHub Actions:
   this machine has Go 1.23.4, while Stage requires the pinned 1.26.5 to build the
   server, and outbound SSH/HTTPS to GitHub is blocked here. Locally the contract,
   unit tests, the real kiosk build, and the headless tiers were exercised; the
   server-connected tier was exercised against a loopback stand-in only.
