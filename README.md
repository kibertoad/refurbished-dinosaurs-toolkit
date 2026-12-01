# Toad Discovery Center

Reusable engineering kit for clean-room restorations of legally owned games.
Projects bootstrapped from
[`toad-discovery-center-template`](https://github.com/kibertoad/toad-discovery-center-template)
use MonoGame, import copyrighted assets from a supported original release, build
their Windows installer with Inno Setup 7, and use Ghidra for static analysis.

This repository contains the durable pieces that should improve in one place. Code that other
repositories run is published as packages from `packages/`; restorations depend on released
versions and keep no copies. See [the architecture](docs/architecture.md).

| Package | Registry | What it does |
|---|---|---|
| [`@scientific-method/executable-reader`](packages/executable-reader) | npm | Reads hash-checked MZ/FBOV originals and runs the bounded instruction reports (`scientific-method`). |
| [`scientific-method-engine`](packages/scientific-method-engine) | PyPI | Instruction analysis behind the reports, and the shared Ghidra headless scripts. |
| [`@scientific-method/standard-checker`](packages/standard-checker) | npm | The documentation standard check and index generator (`standard-checker`). |
| [`RefurbishedDinosaurs.Core`, `RefurbishedDinosaurs.LegacyFormats`](packages/dotnet) | NuGet | Runtime asset installation, presentation primitives and bounded legacy readers. |
| [`RefurbishedDinosaurs.Media.Smacker`, `.Avi`, `.Fli`, `.Playback`, `.Audio`](packages/dotnet) | NuGet | Independent managed movie codecs, host-driven playback and audio buffer/lifetime helpers. |
| [`dinorefurb-dosbox-session`](packages/dosbox-session) | PyPI | Owned rust-dos debugger sessions for research tooling, on the pinned rust-dos v1.9.2: the emulator process, rust-dos's machine-wide run lock in one folder for the machine, private drives, muted host audio, session records, request IDs, operation observation, guarded writes to stopped guest memory against a caller's field contract, strict-match save states and checkpoints that later runs start from, and an event log checked against the caller's event schemas and versioned outcome contract. Windows only. |
| [`RefurbishedDinosaurs.LiftChecker`](packages/lift-checker) | NuGet | A .NET tool (`dinorefurb-lift`) that records cases from a run of a real-mode DOS program in Spice86, checks the C# Spice86 generates against the program's own code on them, and writes the lift states into the function inventory. Bundles Spice86 at a pinned commit. |
| [`dinorefurb-disc-archiver`](packages/disc-archiver) | PyPI | Personal archival copies of discs a player owns, in every common image format, through redumper or cdrdao, with a window for players (`disc-archiver`, `disc-archiver-gui`). |

Used in place from this repository:

- `actions/`: composite GitHub Actions for repository verification, the
  documentation standard check, a pinned, signature-checked Inno Setup 7
  compiler, a pinned, hash-checked Kaitai Struct compiler, and verified software OpenGL for
  Windows smoke tests. See [the actions reference](docs/actions.md).
- `tools/Verify-Repository.ps1`: configurable legal-boundary and repository-size
  enforcement used before builds and releases.
- `schemas/`: JSON schemas for the asset and repository policy contracts.
- `docs/`: the living restoration handbook and decision records distilled from
  the Chaos Overlords and Conqueror A.D. 1086 restorations, including
  [the bounded evidence reporter guide](docs/bounded-evidence-reporters.md),
  [the documentation standard check](docs/documentation-standard-check.md),
  [disc archiving](docs/disc-archiving.md),
  [the shared runtime libraries](docs/runtime-libraries.md) and
  [moving from vendored copies to the packages](docs/migrating-to-scientific-method.md).

## Build

```powershell
pnpm install
pnpm run typecheck; pnpm run lint; pnpm run format:check; pnpm run test
python -m pip install -e packages/scientific-method-engine
python -B -m unittest discover -s packages/scientific-method-engine/tests -p 'test*.py'
python -m pip install -e packages/disc-archiver
python -B -m unittest discover -s packages/disc-archiver/tests -p 'test*.py'
python -m pip install -e packages/dosbox-session
python -B -m unittest discover -s packages/dosbox-session/tests -p 'test*.py'
dotnet build packages/dotnet/RefurbishedDinosaurs.slnx
dotnet test --project packages/dotnet/RefurbishedDinosaurs.Core.Tests/RefurbishedDinosaurs.Core.Tests.csproj
sh packages/lift-checker/checkout-spice86.sh ../spice86-pinned
dotnet test --project packages/lift-checker/tests/RefurbishedDinosaurs.LiftChecker.Tests.csproj -p:Spice86Root=../spice86-pinned
./tools/Verify-Repository.ps1
```

Releases are published from CI; see [releasing](docs/releasing.md). No original game assets,
analysis databases, extracted executables, or other proprietary material belong
in this repository.

Start a new restoration from the template repository, then read
[`docs/restoration-playbook.md`](docs/restoration-playbook.md).
