# ADR 0056: the lift checker is a toolkit package that bundles Spice86 at a pinned commit

Status: accepted.

## Context

The work protocol's lift section asks for a checker that runs each function's generated C#
against the original's code on recorded cases and writes the lift states into the function
inventory. A first one was written inside one restoration, for a real-mode DOS program that
Spice86 runs and lifts. Nothing in its code is specific to that game: what it knows about a
program is in a config file, and the inventory layout (`coverage/<build>/<file>.tsv` with its
`.provenance.tsv`) is the protocol's. Every restoration of a real-mode DOS game would need the
same tool, so it belongs here ([ADR 0001](0001-repository-boundary.md)).

The checker runs Spice86 in-process and uses four Spice86 features that no nuget.org release of
Spice86 has: an event for each DOS or BIOS service call, the generator's `AsmExact` level
(`--GeneratedCode`), state capture and restore for the PIC, the PIT
and the EMS driver (`Machine.CaptureDeviceState`), and a hold on hardware interrupt delivery
(`HardwareInterruptGate.HoldDelivery`). nuget.org's newest Spice86 is 16.1.0, from August 2026. Spice86
publishes a pre-release package for each master commit only to GitHub Packages, which needs a
GitHub token even to read, and its `latest` GitHub release is rebuilt from master and replaces its
assets, so a build from it cannot be repeated.

The checker also depends on Spice86's exact behaviour: the code generator writes the C# that is
checked, and the interpreter runs the original's copy. A different Spice86 can change a
function's lift state, so the Spice86 a state was checked with is part of its provenance.

## Decision

1. The checker is `packages/lift-checker/`, published to nuget.org as the .NET tool
   `RefurbishedDinosaurs.LiftChecker` (command `dinorefurb-lift`). It is released by the
   `release:*` label of the PR that changes it, with its own version and
   `dinorefurb-lift-checker@<version>` tags. The runtime packages' shared version is not used: the
   checker is research tooling that no restored game ships, and its releases follow Spice86 pins
   the runtime packages have nothing to do with. Its release jobs are in `release-dotnet.yml`, so
   the nuget.org trusted-publishing policy that names that file covers it.
2. `packages/lift-checker/Spice86.props` pins a Spice86 repository and commit. The build takes a
   checkout with `-p:Spice86Root` and refuses one at another commit. CI and the release check out
   the commit with `checkout-spice86.sh`, build Spice86 from source with the checker and pack its
   assemblies into the tool, with Spice86's Apache-2.0 licence and notice under
   `licenses/Spice86/`.
3. The tool carries the native libraries of the platforms it supports (Windows x64 and arm64,
   Linux x64 and arm64, macOS) and no native debugger symbols. With all twenty runtimes and their
   symbols that Spice86's UI packages bring, the package is 224 MB, close to nuget.org's 250 MB
   limit; trimmed, it is 64 MB.
4. The tool knows its own version and the Spice86 commit it was built with. `record` writes the
   generator's revision beside the generated code (`lift-provenance.json`), `check` writes the
   generator, checker and harness revisions into `summary.json`, and `inventory` copies them into
   the inventory's provenance file. The revisions are no longer typed on the command line, so
   they cannot disagree with what ran.
5. The restoration-template lookups go: `--game-dir` replaces reading `GAME_DIR` from
   `.artifacts/local-inputs.json`, and `--repository` (default: the current directory) replaces
   finding the checkout by `tools/project-config.json`. The config keeps the protocol's inventory
   layout.
6. The generated code is recorded and checked at Spice86's `AsmExact` level, where registers, flags
   and memory equal the original's after every instruction. The default level drops values that no
   observed caller reads, so the checker's comparison of every register and flag at the return would
   report correct code as disagreeing. Comparing only the outputs the generator lists was rejected:
   the check would then trust the analysis of the generator it is checking. A lift state covers the
   `AsmExact` code, which is longer and less readable than the default level's.

## Consequences

- A restoration needs no Spice86 of its own for the checker, and every checkout that pins the
  same tool version runs the same Spice86.
- Moving to another Spice86 is a change to `Spice86.props` and a release. A Spice86 fix that the
  checker needs waits for that release.
- When a nuget.org release of Spice86 has the four features, the checker can take Spice86 by a
  `PackageReference` instead. The tool's interface stays as it is; the package's contents and
  build change.
- The CI job and the release build Spice86 from source, which adds a shallow fetch and a Spice86
  build to each run.
