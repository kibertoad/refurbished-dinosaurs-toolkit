# Toolkit architecture

The toolkit is a monorepo of independently published packages. Restoration repositories and the
template install those packages from their registries and never copy toolkit source. The
decisions behind this layout are recorded in
[ADR 0002](decisions/0002-published-package-monorepo.md).

## Layout

```text
packages/
  executable-reader/         npm   @scientific-method/executable-reader   TypeScript
  standard-checker/          npm   @scientific-method/standard-checker    TypeScript
  scientific-method-engine/  PyPI  scientific-method-engine               Python
  dotnet/                    NuGet RefurbishedDinosaurs.Core,
                                   RefurbishedDinosaurs.LegacyFormats,
                                   RefurbishedDinosaurs.Media.{Smacker,Avi,Fli,Playback,Audio} C#
  disc-archiver/             PyPI  dinorefurb-disc-archiver               Python
  dosbox-session/            PyPI  dinorefurb-dosbox-session              Python
  lift-checker/              NuGet RefurbishedDinosaurs.LiftChecker       C# (.NET tool)
actions/    composite GitHub Actions, consumed by commit SHA
tools/      repository-level scripts (Verify-Repository.ps1, release planning, CI area
            selection and the tools' test run, and lib/ for the changed-file reading both share)
schemas/    JSON schemas for asset and repository-policy contracts
docs/       the restoration handbook, this document and the decision records
```

Each directory under `packages/` holds everything one release needs: source, tests, README and
package metadata. A change under a package's directory is what makes that package eligible for
a release.

## Packages

### @scientific-method/executable-reader

Reads legacy executables from the hash-checked original and runs instruction reports through the
engine.

- Verifies the source's XXH3-128 hash (`xxh3`) against the query before reading anything else.
- Parses the MZ header and relocation table and the Borland FBOV overlay envelope: descriptors,
  fixups and trampolines. Rejects NE, LE, LX and PE behind an MZ stub, except that `imports` reads
  PE and NE files itself.
- Derives relocation membership, canonical trampoline targets, overlay exports and format-table
  counts from the source, and enforces `formatControls`. A query may not supply any of these.
- Owns the `pointers` inventory, the `table` contents report, the `bodies` report on where function
  bodies lie by file region, the `imports` report on PE32
  and PE32+ import tables and NE relocation chains, and `unpack`, which writes the unpacked form of an LZEXE, EXEPACK or PKLITE executable by
  a documented layout rule. These run without the engine.
- Provides the `scientific-method` command. For every other command it builds a prepared config
  and pipes it to `python -m scientific_method_engine <command> -`.
- Exports `legacy-image`, `pointer-inventory`, `table-contents`, `body-layout`, `pe-imports`, `ne-imports` and `unpack` as a library for
  restoration repositories' own Node tools.

This is the required entry point for original MZ/FBOV executables. PE32 and synthetic sources pass
through to the engine, which parses them itself, except in the `table` report, which reads a PE32
section table and base relocation directory in the reader, and the `imports` report, which reads
the PE import tables and the NE relocation tables in the reader.

### scientific-method-engine

Analyses instructions and emits `bounded-x86-v1` reports.

- Decodes segmented 16-bit and i386 instructions with Capstone and takes their semantics from
  pypcode's SLEIGH p-code (ADR 0003). It follows bounded paths and reports effects,
  arguments, returns, memory accesses, guards, incoming calls, allocation, dispatch, operands,
  call targets, callee graphs, function bounds and site ownership, and the call targets a function
  inventory lacks.
- Parses PE32/i386 sources and derives their section mappings.
- Keeps repeated raw caller and operand searches in a local, content-keyed `scan-index` SQLite corpus (ADR 0049).
- Ships the shared Ghidra headless scripts as package data. `scientific-method-engine
  ghidra-scripts` prints their directory for `analyzeHeadless -scriptPath`.
  `RunQueryPlan` composes bounded read-only reporters in that same session with an
  audit and per-target controls ([query plans](query-plans.md)).
- Carries fixes that Ghidra has not released as diffs. `ghidra-patch` applies them to a copy of a
  Ghidra release and checks the copy (ADR 0057).
- Run directly, it trusts whatever relocation data a config supplies, so direct use is limited to
  synthetic inputs, PE32 sources and already checked mappings.

The commands, limits and acceptance rules are in
[the bounded evidence reporter guide](bounded-evidence-reporters.md).

### @scientific-method/standard-checker

Checks a restoration's `spec/`, `parity/` and `deviations/` against version 1 of the dinorefurb
Documentation Standard, regenerates the spec indexes and `PARITY.md`, writes validation run files on
request and compiles Kaitai definitions. Its command is `standard-checker`. It does not read
executables or evidence reports. The `actions/check-documentation` composite action runs it in CI.
See [the documentation standard check](documentation-standard-check.md).

### RefurbishedDinosaurs runtime libraries

Dependency-free .NET libraries for the restored games themselves. Core holds asset fingerprints,
manifests, staged installation, content locations, diagnostics, deterministic validation, safe
persistence, viewport math, input snapshots and action bindings, indexed palettes and an indexed
PNG writer. LegacyFormats holds
bounded PCX, BMP, CUE/CDDA, raw Mode 1, ISO-9660, InstallShield (major versions 0, 5 and 6) cabinet and 16-bit PCM
WAVE readers, and `OriginalContentSource`, which reads the original from a directory, an `.iso` image,
a cue/bin raw disc image, a CD in any other image form (CloneCD, Alcohol MDS, Nero NRG, ISO with WAVE audio) as one `disc-image` kind (ADR 0048), an InstallShield cabinet set (ADRs 0014, 0019, 0020 and 0021) or an InstallShield 3 archive (ADR 0018) through one interface. LegacyFormats references Core, so the two are built, versioned and published together.
Media.Smacker, Media.Avi, Media.Fli, Media.Playback and Media.Audio are independent, dependency-free NuGet
libraries. Smacker was moved from LegacyFormats; runtime package IDs and namespaces use
RefurbishedDinosaurs, while research tooling retains ScientificMethod. See ADR 0005 and
[the shared runtime libraries guide](runtime-libraries.md), which also holds their migrations.
The .NET packages share the existing scientific-method-dotnet release tag/version series.
Every public member has XML documentation, and the build fails without it.

### dinorefurb-disc-archiver

Makes personal archival copies of discs a player owns
([ADR 0004](decisions/0004-personal-disc-archiving.md)).

- Reads the disc through redumper or cdrdao, or copies a data-only disc's 2,048-byte sectors
  itself, and keeps the dump unchanged. Times single-sector reads itself, on Windows, to measure
  DPM for protections that check where sectors lie
  ([ADR 0051](decisions/0051-dpm-measurement.md)), and where the Q subchannel gives other
  sectors' addresses, for protections that time a drive's hunting there
  ([ADR 0054](decisions/0054-q-seek-timing.md)). Has redumper reread sectors whose subchannel Q
  failed, and merges the subchannel of several dumps of one disc
  ([ADR 0055](decisions/0055-subchannel-from-several-dumps.md)).
- Reads and writes split and one-file BIN/CUE, CloneCD, Alcohol 120% MDS/MDF and Nero NRG
  ([ADR 0047](decisions/0047-alcohol-and-nero-images.md)). Reads and writes CHD through chdman.
  Writes ISO with FLAC, WAV or Ogg audio tracks (through ffmpeg for the compressed ones), ISO, the
  extracted files, and the documentation standard's `GAME_DIR` layout of the disc's files and raw
  audio tracks. Reads the ISO 9660 file system with pycdlib.
- Reads each format back and compares it with the dump by format-independent content hashes,
  and writes `rip-manifest.json`, with each content hash as SHA-256 and XXH3-128.
- Checks the disc against a restoration's disc profile (`schemas/disc-profile.schema.json`), and
  checks another copy against a manifest, identifying audio a drive's read offset has shifted.
  Corrects a cdrdao dump by the drive's read offset when given it.
- Provides `disc-archiver` and the Tk window `disc-archiver-gui`. Both require the personal-use
  notice to be accepted before copying.
- Downloads the redumper release pinned in `redumper.json` when redumper is missing, checked by
  SHA-256, and otherwise falls back to cdrdao and then the data track copy.
- Each release also attaches standalone downloads for Windows, macOS and Linux, built with
  PyInstaller by `packaging/build_bundle.py`, which need no Python.

Restorations do not depend on it in code: players and researchers run it before an import. See
[disc archiving](disc-archiving.md).

### dinorefurb-dosbox-session

Owns rust-dos debugger sessions for a restoration's research tooling
([ADR 0040](decisions/0040-rust-dos-session-backend.md)). It ran DOSBox-X sessions too until
[ADR 0050](decisions/0050-rust-dos-only-sessions.md) removed them; the package keeps its name.

- Runs the pinned upstream rust-dos v1.9.2 Windows x86-64 release through its HTTP debug server,
  which the package speaks with the standard library. It refuses a server without API version 1
  and the features it relies on.
- Launches the emulator inside a job that Windows ends when the owner process ends
  ([ADR 0030](decisions/0030-owned-emulator-ends-with-its-owner.md)), waits for a marker the
  guest writes once its drives are set up, and starts the target stopped at its entry.
- Has rust-dos take its machine-wide run lock, shared or exclusive, in one folder for the
  machine, and refuses the session within seconds when rust-dos cannot take it
  ([ADR 0052](decisions/0052-rust-dos-run-lock.md)). rust-dos also quits when the owner ends
  (`--exit-with-parent`).
- Gives each run an empty writable C:, mounts media read-only and mutes host audio by default
  (`--audio-output null`).
- Writes a session record, gives every request an ID from its client's own namespace, tracks
  operations through the server's journal, finds a continuation whose reply was lost there, and
  reports an observation that runs out of time as pending.
- Writes to stopped guest memory only for fields in a contract the caller supplies. The server
  refuses the write if the bytes differ or the machine changed since the field was read
  (`If-State-Seq`), and the session reads the write back. A refused or failed write fails the
  run. The package has no default contract.
- Saves and loads the whole machine, with rust-dos's strict match by default, hashes each state's
  files and checks that a load stops where the state was saved. A checkpoint keeps a copy of C:,
  and a later run starts from it on a fresh copy
  ([ADR 0041](decisions/0041-rust-dos-save-states.md)).
- Places the emulated Sound Blaster and Ultrasound through a configuration file it writes and
  validates, and nothing else of rust-dos's configuration file reaches the run
  ([ADR 0046](decisions/0046-rust-dos-sound-cards.md)).
- Keeps an event log when asked: JSON lines synced as they are written, each event checked
  against the caller's schemas, ending in an outcome that fits the caller's versioned contract
  and records the count and an ordered hash of the events. The header records the schemas, the
  contract and hashes of modules the caller names, which must be imported before the session
  starts. A log is read against the contract it recorded and the outcome the caller expected,
  and reading names the check that failed.
- Known rust-dos incompatibilities are investigated and fixed through upstream PRs.
- Windows only.

What a run means stays in the restoration. A restored game never depends on this package.

### RefurbishedDinosaurs.LiftChecker

The lift checker for real-mode DOS programs that Spice86 runs and lifts, as a .NET tool
(`dinorefurb-lift`).

- `record` runs the program in Spice86 in-process, headless and on Spice86's cycle clock, plays a
  scripted input by cycle and saves cases at the entries of the inventory's functions; Spice86
  generates the C# from the same run. The program can be one that another program of the game
  starts, and a CD image can be mounted.
- `check` runs each case as the original's code and as the function's generated method, with
  hardware interrupts held, device state restored and port reads replayed, and compares the two
  copies' events, memory and registers.
- `inventory` writes the lift states and the generator, checker and harness revisions into the
  inventory and its provenance file, from one or several recordings of the program
  ([ADR 0058](decisions/0058-separate-lift-recordings.md)).
- Builds Spice86 from source at the commit `Spice86.props` pins and carries its assemblies, since
  no nuget.org release of Spice86 has the features the checker uses
  ([ADR 0056](decisions/0056-lift-checker-bundles-pinned-spice86.md)).

What a program is (its hash, drive layout and input script) is in a config the restoration keeps;
cases, generated code and reports stay in its `GAME_DIR`. A restored game never depends on this
package.

## The reader-engine contract

The reader and engine are released separately and agree through a prepared-config protocol, not
through matching version numbers.

- The reader adds `preparedProtocol` to every config it pipes on stdin.
- The engine removes it and refuses to run when the number differs from its own, naming both
  packages in the error. A config file given to the engine directly may not contain the field.
- Any change to the shape of a prepared config increments the protocol in both packages in the
  same pull request, and both are released.
- `EVIDENCE_PYTHON` selects the interpreter the reader starts. That interpreter must be able to
  import `scientific_method_engine`.

## Languages and tooling

- npm packages are written in TypeScript under `strict`, using only erasable syntax. Tests and
  local runs execute the `.ts` sources directly with Node 24's type stripping. Publishing compiles
  to JavaScript with declaration files, because Node refuses to strip types under `node_modules`.
- The Node workspace uses pnpm. oxlint lints and oxfmt formats the TypeScript.
- The Python packages build with hatchling and are tested with `unittest`. The disc archiver pins
  pycdlib and `xxhash` (the engine's version) and uses only the standard library otherwise; its
  window is tkinter. The session package has no dependencies; its tests run on Windows.
- The engine pins Capstone and pypcode, because reports depend on the decoder and the
  instruction specification they used.
  Its `test` extra adds Unicorn, the concrete oracle for synthetic tests. Unicorn's core is GPLv2,
  so it is never a runtime dependency.
- The source hash is XXH3-128, as the documentation standard uses. The engine pins `xxhash` and
  the reader pins `@node-rs/xxhash`, the reader's only runtime dependency; its synchronous API
  keeps `run` and `prepare` synchronous.
- The .NET packages keep the existing build settings, including the source-file line limit.

## Releasing

| Ecosystem | Version decided by | Published by | Authentication |
|---|---|---|---|
| npm | a Changesets file in the pull request | `changeset version` pushed to `main`, then `changeset publish` | npm trusted publishing (OIDC), with provenance |
| PyPI | a `release:major`, `release:minor` or `release:patch` label on the merged pull request | a path-gated workflow on `main` | PyPI trusted publishing (OIDC) |
| NuGet | the same labels | a path-gated workflow on `main` | NuGet trusted publishing (OIDC) |

For PyPI and NuGet, the next version is the latest release tag of that package bumped by the
label, and the workflow tags the release. A pull request that changes a gated path carries exactly
one release label, or `release:skip`. No registry token is stored in the repository.

## What stays out of packages

Software OpenGL provisioning lives in a composite action: it verifies and stages a third-party
driver outside build outputs; games retain backend selection and package policy.

The composite actions, `Verify-Repository.ps1`, the schemas and the handbook are consumed in
place: actions by commit SHA, the rest by reading this repository. Game-specific formats,
fingerprints, rules, names and findings stay in each restoration repository, as
[ADR 0001](decisions/0001-repository-boundary.md) sets out.

Media.Audio owns buffer conversions and backend-neutral disposal. WAVE container code remains
in LegacyFormats. Save payloads, audio routing and bindings remain restoration-owned (ADR 0006).
