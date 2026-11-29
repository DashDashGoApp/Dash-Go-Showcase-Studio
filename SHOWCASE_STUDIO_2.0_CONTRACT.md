# Dash-Go Showcase Studio Contract

Studio packages a pinned, staged Dash-Go baseline with fictional local fixtures. It has no real update capability, does not use real calendar/account data, and runs only on loopback.

- **Hub:** city selector plus Start Tour; no scenario grid is exposed to the user.
- **Tour:** opens one real Dash-Go destination at a time: App Launcher, Grocery, Chore Wheel, Routines, Family Message Board, and Dashboard Control.
- **Tour previews:** Lists dock and sample weather alert are temporary, Studio-labeled, and removed on any Tour exit. Normal dashboard settings stay unchanged.
- **Fixtures:** six major U.S. demo cities; synthetic location data only.
- **Messages:** ordinary household messages plus Studio-only discovery messages.
- **Location:** search/preview is allowed with synthetic results; all final location writes are rejected by the server with `studio_location_locked`.
- **Guardrails:** host/system actions, updates, live external setup, imports/restores, external notifications, security/PIN changes, and host diagnostics are denied at the staged server boundary.
- **Showcase View:** Fit Display plus three landscape and three portrait private browser-window and matching CSS viewport presets, all session-only to the Studio browser. It never alters the OS display or a real Dash-Go setting.
- **Lifecycle:** a Start/Restart Tour creates fresh data; normal Studio close removes session workspace and browser profile.
- **Windows:** GUI launcher for users; console companion reserved for Builder validation and support actions.

## Runtime contract matrix (Task 3.1)

`internal/studiohost/dashgo_runtime_contract_matrix.json` is Studio's
machine-readable inventory of every remaining Dash-Go runtime assumption. It
classifies each assumption as one of:

- **contract-owned** — a native `dashgo-showcase/v1` capability or readiness
  guarantee that Dash-Go must declare and satisfy;
- **legacy-only** — a compatibility-bridge behavior allowed only for reviewed
  older releases that do not declare a native contract;
- **studio-owned** — Studio package layout, fictional fixtures, browser-marker
  expectations, and the exact scenario presentation corpus.

The matrix inventories the relevant application/data paths, source and packaged
server binaries, all seven calendar fixtures and the four writable candidates,
synthetic configuration/weather data, readiness endpoints, and every
browser-visible route that must resolve before Studio opens a browser.

The immutable beta materializer reads this matrix while inspecting
`release/showcase-contract.json`. A native beta with a missing capability stops
in the materialization step with a deterministic report that names the missing
capability, its consuming Studio assumption, and its reason. Stage loads the
same matrix again before selecting native mode, so a malformed or incomplete
native declaration never reaches browser generation, package assembly, or the
Windows installer proof.

The matrix does not turn Studio-owned fixture names or package filenames into
Dash-Go public API. It makes those dependencies explicit and testable while
keeping Contract v1 narrow. An absent declaration may still use the reviewed
legacy bridge; a malformed or incomplete declaration is never silently
reinterpreted as legacy.

## Executable native launch plan (Task 3.2)

Studio embeds the same matrix into its host binary and compiles the native
portion into one launch plan. When a packaged Dash-Go release declares native
Contract v1, Studio derives the declaration path, activation environment names
and values, disposable `scenario/data` root, manifest path, readiness/status
routes, writable-calendar requirements, and browser route probes from that
plan. It verifies that the matrix data root resolves beneath Studio's private
state root and that the seeded manifest exists before it starts Dash-Go.

The native status and browser checks also consume the plan directly. This
removes duplicate hard-coded native capability, route, and calendar lists from
the launcher while keeping legacy-only adapters explicitly separate. A bad
embedded matrix, missing manifest, mismatched private data root, malformed
native declaration, or incomplete status remains a fail-closed startup error.

## Candidate runtime-plan evidence (Task 3.3)

For a native candidate, `candidate-provenance.json` is both release identity
evidence and a reproducible runtime-plan witness. It binds the Studio matrix and
the packaged Dash-Go declaration by SHA-256, lists the capabilities verified as
true, and records the activation, readiness, writable-calendar, and browser
route plan that Studio will use. The Windows installer lane re-derives and
compares that witness from its staged package before it builds or launches the
installer.

## Native presentation and safety extension

Native `dashgo-showcase/v1` deliberately owns scenario activation, disposable data,
calendar writeback scope, cache readiness, status reporting, and static scenario
assets. It does not own Studio's Tour, presentation controls, fixture-only
location behavior, or host-action restrictions. Stage therefore installs one
checked Studio-owned extension onto a native source extraction before invoking
Dash-Go's source-owned browser-asset generator.

That extension adds the Tour and Showcase View split sources, Studio CSS, the
location-lock bridge, offline synthetic weather, geocoding, curated event-map lookup, and server-side denial of
external, security, update, host-system, import/restore, and diagnostic actions.
It also adds the Studio session-calendar controls and mutations that sit above the
native manifest allowlist: enabled writable scenario calendars can be edited,
moved, or have a series removed, every response is marked `sync: session`, and
no provider synchronization is queued. It is not the legacy runtime/data overlay:
it does not replace native data-root, manifest, calendar allowlisting, cache, or
readiness behavior. Native Stage validates the extension and its final manifest
order, and PR, Stage, and prepublication lanes run its hermetic installer
regression.

## Showcase View sizing contract

Normal non-kiosk startup uses a bounded bootstrap window while Chromium starts,
then waits with a bounded retry for the private DevTools endpoint. The preferred
content size is 1600 × 900; smaller work areas receive the largest proportional
16:9 fit that remains at least 1024 × 600. The selected window is centered in
the active display work area and no operating-system display setting changes.

Device previews keep the requested CSS viewport exact. Studio computes one
uniform scale from the available width and height, sizes the native browser
contents to that same aspect ratio, centers the window, and applies Chromium's
device-metrics override. It never independently clamps width and height, never
upscales a preview beyond 100 percent, and reports CSS dimensions, native host
dimensions, and scale percentage in the Showcase View panel. Presentation Fit
clears emulation and maximizes the normal high-DPI browser window.

## Source-owned browser asset generation

Studio does not reimplement current Dash-Go JavaScript or CSS bundle semantics.
When a staged source exposes
`cmd/dashboard-control-server/runtime_assets.go`, Studio runs that source-owned
implementation with the selected pinned Go compiler for both generation and
verification. This keeps minification, identifier-retention, manifest order,
headers, cache-buster checks, and future generated-asset rules identical to the
Dash-Go runtime that will later verify and serve the package.

The manifest-only Python generator is a legacy fallback solely for reviewed
older sources that do not expose the standalone runtime-assets implementation.
A source-owned implementation that fails to compile, generate, or verify is a
blocking compatibility failure; Studio never silently falls back to its legacy
generator after selecting the source-owned path.

## Native client contract (Dash-Go 2.0.0)

Dash-Go 2.0.0 adds a second client: `dashgo-kiosk`, a Rust X11 kiosk that is
packaged as `dashgo-kiosk-linux-<arch>` and needs `kiosk-data/` paint tables to
paint anything. Studio keeps its browser session, and additionally treats the
native client as a candidate obligation (plan rule S1):

- **Selection.** Any candidate whose staged source carries `app/kiosk` is proven;
  any candidate at or above `2.0.0` must carry it, and otherwise Stage fails
  closed. Pre-2.0.0 baselines stay browser-only and are labelled as such.
- **Build.** `studio.manifest.json > nativeClient` pins the crate path, Rust
  toolchain, static musl target, packaged binary name, and `kiosk-data` path.
  Stage builds with `--locked` and writes only the compiled client plus its paint
  tables and theme fixtures into the package; the crate's `target/` never ships.
- **Proof.** The client is exercised with no display server through its own
  commands: `shots` over the packaged paint tables, `--scene-name splash --png`
  for the launcher's boot page, then `shots --port` and `data-probe --port`
  against the staged Showcase server. The proof document
  (`native-client-proof.json`) records the binary SHA-256, ELF identity, the
  `kiosk-data` digest, and the frames, scene items, and dashboard sources
  observed. A missing frame, an empty scene, an unpainted (dynamic-loader) binary,
  or a server that is not natively ready fails the candidate.
- **Windows.** `dashgo-kiosk` is an X11 Linux client, so the Windows payload does
  not carry it and the installer lane never runs it. That lane validates the
  proof's identity and evidence instead, and rejects a `2.0.0` candidate with no
  native client.

The headless modes are Dash-Go's, not Studio's: `dashgo-kiosk shots` runs the real
frame loop and scene builder with no `$DISPLAY`, so a proof failure is a client
failure. See `docs/STUDIO_2.0.0_AUDIT.md`.
