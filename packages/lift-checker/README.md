# RefurbishedDinosaurs.LiftChecker

A checker for the lift that the work protocol describes, for real-mode DOS programs that
[Spice86](https://github.com/OpenRakis/Spice86) runs and turns into C#. It records cases from a run
of the original in Spice86, runs each function's generated C# against the original's own code on
those cases, compares what the two did, and writes each function's lift state into the function
inventory.

It holds nothing of any game. What it knows about a program is in a config file the restoration
keeps (see [The config](#the-config)), and everything it reads or writes from the game stays in
`GAME_DIR/lift/`.

## Installing

A .NET tool, for .NET 10 on Windows, Linux or macOS:

```sh
dotnet tool install --global RefurbishedDinosaurs.LiftChecker
dinorefurb-lift version
```

In a restoration, pin it in the tool manifest instead (`dotnet new tool-manifest`, then
`dotnet tool install RefurbishedDinosaurs.LiftChecker --version <version>`), so every checkout runs
the same checker.

### The bundled Spice86

The checker runs Spice86 in-process and needs Spice86 features that no nuget.org release of
Spice86 has yet: an event for each DOS or BIOS service call, the generator's `AsmExact` level
(`--GeneratedCode`), state capture and restore for the PIC, PIT and EMS driver, and a hold on
hardware interrupt delivery. The package is built against Spice86 from source at the commit that
`Spice86.props` pins and carries Spice86's assemblies, with Spice86's licence and notice in
`licenses/Spice86/`. `dinorefurb-lift version` prints that commit. The record, the generated code
and the check all come from the bundled Spice86, so a restoration needs no Spice86 of its own for
the checker. [ADR 0056](https://github.com/kibertoad/refurbished-dinosaurs-toolkit/blob/main/docs/decisions/0056-lift-checker-bundles-pinned-spice86.md)
records the decision.

## Commands

```sh
dinorefurb-lift record --config <file> --game-dir <dir> --installed <dir> --work <new run folder> [--cd <image>] [--frames <dir>] [--repository <dir>]
dinorefurb-lift check --config <file> --game-dir <dir> --installed <dir> --work <same run folder> [--cd <image>] [--function SSSS:OOOO] [--repository <dir>]
dinorefurb-lift inventory --config <file> [--config <file> ...] --game-dir <dir> [--repository <dir>]
dinorefurb-lift version
```

`record` and `check` run the original program, so under the work protocol they hold the machine's
run lock, shared, as a run in another emulator does:
`rust-dos lock shared --wait 5 -- dinorefurb-lift record ...`. The checker does not take the lock
itself.

`--game-dir` is the restoration's `GAME_DIR`. `--repository` is the restoration's checkout and
defaults to the current directory; the inventory is `coverage/<build>/<inventoryFile>.tsv` in it,
with its `.provenance.tsv` beside it. `--installed` is an installation of the game, which goes on
C: as the config says. `--cd` is a CD image (`.cue` or `.iso`), which `record` and `check` mount at the
config's `cdDrive` before the program's first instruction. The checker only reads it, and does not
check its hash.

Exit codes: 0 when the command finished, 1 when it failed (a missing or malformed file, an
executable whose SHA-256 is not the config's or that is not an MZ EXE, a `checkedProgram` that never
ran, generated code that is not at the `AsmExact` level or does not compile, a case recorded with
the EMS driver under a config that turns it off, a program Spice86 could not start or run on), 2 for a usage error.

### record

`record` checks the input script, makes a new copy of the run's C: folder, `--work/c`, as the
config says, in place of the one an earlier record left, and starts the program in Spice86
with no window, no debugger servers, no sound output and Spice86's cycle clock
(`--InstructionTimeScale`, `--ClockStartTime`, `--RenderingMode Sync`), and plays the config's
input script, each key and mouse event at a fixed cycle through Spice86's input hub. It puts an
execution breakpoint at the entry of every function in the inventory, mapped to where Spice86
loaded the image (the CS the program starts with less the MZ header's initial CS).

When the config has a `checkedProgram`, the breakpoints go in when DOS loads that program from C:,
at the segment DOS loads it at. Its SHA-256 is checked again then, since the programs before it can
have written to the file. Programs that one parent starts in turn are loaded at the same address, so
an entry counts only while the checked program is in memory. A call open when the program exits is
dropped. So is one open when the program starts another one over its own code, as a program does
that gives back most of its memory first; its entries count again once that program has ended. Loads
of the program at another segment than its first one are counted and not recorded. `record` fails
when the program never ran, and lists the programs DOS loaded.

For the first `casesPerFunction` calls of each function, preferring calls whose registers differ
from the calls already kept, it saves a case in `GAME_DIR/lift/cases/<file>/<start>/<n>/`: the
registers and flags at entry, the first 1088 KiB of memory, the address the call returned to and
whether it was near or far, the registers at the return, every port read the call made outside
hardware interrupts, the files DOS had open, and the state of the interrupt controllers, the
timer, the EMS driver with all its pages, and MSCDEX and the CD-ROM drive when `--cd` is supplied.
The EMS pages are in a file of their own, `ems.json.gz`, and hold up to 8 MiB
a case when the program has allocated all of them. A call that never returns, or that
reads ports more than 50,000 times, is not kept.

Spice86 generates the C# with `--GeneratedCode +CheckBuild,+AsmExact`. At the `AsmExact` level the
registers, flags and memory equal the original's after every instruction, and DOS and BIOS services
are called through their interrupt vectors. At Spice86's default level the generator leaves out
register and flag values that no observed caller reads, so a function can return with other
registers than the original's and `check` would report it as disagreeing; `check` refuses generated
code that is not at the `AsmExact` level. The lift states are therefore about the `AsmExact` code in
`GAME_DIR/lift/generated/`, and say nothing about code Spice86 generates at its default level.
`CheckBuild` prints every port access on its own. Leave `--GeneratedCode` out of the config's
`spice86Arguments`. When the run ends at `stopAfterCycles`, Spice86 writes its dump to
`--work/dump`, and the generated C# in it is copied to `GAME_DIR/lift/generated/<file>/`, so the
cases and the generated code come from the same run. Beside the code, `lift-provenance.json` names
the Spice86 that generated it, the checker that recorded it, and the build and SHA-256 of the
program. For a `checkedProgram` it also has the segment it ran at and the inventory functions that
ran, and Spice86's `manifest.json` is kept beside it. The generated code then holds every program of
the run. A function gets a method only when the checked program ran it and the method has the
function's own segment and offset, so another program's function at its address does not stand for
it. A function that the checked program only runs on into from the instruction before it gets none
either: its code is in the method of the function before. When two programs called different
functions at one address, the generator has a method for each, and `check` takes the one that starts
with the instruction the checked program was entered at. Two builds whose configs name the same
`inventoryFile` share these folders, so `check` and `inventory` refuse files that another build's
record or check left there. `record` deletes the last record's cases and generated code, and the
reports about them, before the run, and fails when Spice86 generated no code from it. So after a
`record`, `inventory` needs a full `check` again.

A program with several recordings, such as one route that talks to people and one that fights, has a
config for each, with its own `recording` name. Then `<file>` in the folders above and below is
`<file>@<recording>`, so the recordings keep their cases, generated code and reports side by side.
Two recordings can run at the same time when each has its own `--work`.

`--frames` saves a BMP of the screen at each input step that names a frame, and at the end.

Spice86 counts one cycle per instruction, a whole `REP MOVS` included, so the config's
`instructionTimeScale` (cycles per emulated second) decides how much work the program does per
timer tick. At 20,000,000 a screen that redraws every tick can take minutes of host time per
emulated second; a lower value makes the run faster.

### check

`check` runs on a new copy of the C: folder, `--work/check-c`, which it deletes and makes again on
each run, so files the program wrote during `record` or an earlier check are not in it. Files a
copy writes stay written for the copies and cases after it.

It compiles the generated code with Roslyn, after two changes that do not change what it computes:
each `InterruptCall` reports the interrupt first, and a subclass overrides every generated
function. In the subclass, the function under check runs as generated; every other one, and the
function itself when it calls itself, runs the original's code from its own address until it
returns past the frame its caller pushed. For each case it then restores memory and registers and
runs two copies:

- the original's code from the function's entry until it returns to the recorded address with the
  stack above its entry level;
- the function's generated method, callees as the original's code.

Before each copy it restores the device state saved in the case. A case without `ems.json.gz`
leaves the EMS driver as the previous copy left it. The CD snapshot includes the drive's door,
media-change and playback state. Mount the same image with `--cd` during `record` and `check`.
For older CD cases without a snapshot, `check` reports `original failed` in `cases.tsv` and skips
both copies. Run `record` again to capture the snapshot. After restoring devices, the checker opens
the files DOS had open at the recorded call's entry at their handles and positions, holds hardware interrupt
delivery (`HardwareInterruptGate.HoldDelivery`) until the copy ends, and gives the copy the
recorded port reads, per port and width in recorded order. No port access reaches a device during
a check. Under the hold the controllers keep the masks the program set, no interrupt reaches the
CPU, and the generated code's `CheckExternalEvents` leaves input and device events pending, as the
interpreter does; the hold lists each request the CPU would have taken and where, which
`cases.tsv` reports for the original's copy.

Both copies log every memory write (address and byte), every port read and write (port, width,
value), every DOS or BIOS service the function's own code calls (from Spice86's service call
observer: vector, selector, service name and the inputs the service binds, or, for a service that
binds none, the registers and flags), every other interrupt it raises (vector), every call it
makes, and every jump into another function's code (target and all registers and flags there).
Where the generated code jumps to another function's method (`return other();`), that function
runs as the original's code until the case returns, and the original's copy stops following its
own branches at the same point. A CPU fault, such as a divide error, is such a jump into the
program's handler. A call that the record saw return elsewhere than to the address it pushed, as
when the callee skips inline data after the call, ends at either address in both copies.

The comparison follows the generated-code checker design in Spice86
(`doc/generatedCodeChecker.md` on kibertoad/Spice86#1, section 4.7):

- Events other than memory writes are compared pairwise, in order, and split each log into
  segments.
- Inside a segment, each address must receive the same sequence of bytes in both copies; the order
  of writes to different addresses is free. With interrupt delivery held and every port access
  starting a new segment, nothing can observe that order, and the interpreter and the generated
  code do write equal bytes in different orders (a far return address: offset first in one,
  segment first in the other).
- A write in the frame region, the stack on the function's entry stack segment from the lowest
  stack pointer either copy reached (less 8 bytes for a push no later event saw) up to the stack
  pointer the function was entered with, that the other copy does not make, or makes with another
  value, is a note and does not make the case disagree. The function pops that memory before it
  returns, and only an interrupt handler could read it, which overwrites it in the original as
  well. A case with notes is `agree with notes`, and the notes are in the reports. Writes at or
  above the entry stack pointer, and below the frame region (with DS = SS, the data segment's
  globals), compare in full.
- A copy keeps its first 200,000 events. Throughout the copy it counts the events other than memory
  writes and hashes them in order, and it also counts the memory writes outside the frame region as
  the copy has reached it at the time of each write. When either copy goes past 200,000 events, the
  kept events are compared up to the last other event both copies kept, and the two hashes, the two
  counts of other events, the two counts of writes outside the frame, the memory at the end and the
  EMS driver at the end, pages that are not mapped included, are compared, with differences in the
  frame region as notes.
- At the return the checker compares all registers and the flags CF, PF, AF, ZF, SF, TF, IF, DF
  and OF. The design compares only the registers the generated method's calling convention lists
  as outputs; this checker is stricter.

Branch coverage comes from the original's copy: the checker decodes the function's body from the
inventory's ranges with Spice86's instruction parser, lists each conditional branch (Jcc, LOOP,
JCXZ) and each indirect jump, and records which way each branch went in each case.

A copy ends without a return after the config's `cycleLimitPerCase` emulated CPU cycles or
50,000,000 events, whichever comes first. Both are counted in the emulated machine, so a case's
outcome does not depend on the host's speed. Spice86 counts a whole `REP` string instruction as
one cycle, so a copy that fills video memory while it waits for a timer tick can write billions of
bytes under the cycle limit; the event limit ends it. A case whose original copy does not return,
or reads ports more often than the recorded call did, counts as a failure of the harness: that
happens when the call waited for a hardware interrupt, whose delivery the check holds. The lifted
copy of such a case is not run.

The reports go to `GAME_DIR/lift/reports/<file>/`:

- `functions.tsv`, per function: cases, agreeing, disagreeing, cases whose original copy failed,
  branch outcomes reached and the unreached ones, indirect jumps, the first difference, cases with
  notes and the first note, the most cycles a copy of an agreeing case took, and the list of the branch
  outcomes reached;
- `cases.tsv`, per case: result, event and cycle counts of both copies, the first difference, the
  notes, whether the original copy returned the registers the recording saw, and the interrupts the
  hold kept from the original's copy;
- `summary.json`: the counts, the `build`, `recording` and `sha256` of the program, and the `generator` (from
  `lift-provenance.json`), `checker` and `harness` revisions.

`--function` checks one function, whose start must be in the inventory, writes
`functions.partial.tsv`, `cases.partial.tsv` and `summary.partial.json`, and writes both copies' events to `reports/<file>/trace/`.

### inventory

`inventory` writes the lift states from `functions.tsv` into the inventory, and the three
revisions from `summary.json` into its provenance file (`lift_generator`, `lift_checker`,
`lift_harness`). A function with a generated method is `lifted`; `stuck` when the harness could not
run the original copy of one of its cases to its return; and `verified` only when every case
agrees, every branch outcome was reached, its body has no indirect jump and decodes to its end, and
the comparison has no gap (below). A function with no generated method is `none`, and an
`excluded` one keeps its state. An inventory row that the last full `check` did not see fails the
command, which then writes nothing. The inventory must have the seven columns
`start size name out_of_scope ranges lift lift_reason`.

With a `--config` for each recording of the program, `inventory` combines their last full checks. The
configs must name the same build, inventory file and SHA-256, and all recordings must come from the
same version of the checker. A function is `none` when no recording has a method for it, and `stuck`
when the harness could not run a case of any recording. The generated code of a recording has only the
paths that the recording took. So `verified` needs one recording whose code was checked on every branch
outcome that any recording lists, no recording with a case that disagrees, and no recording with an
indirect jump or a decode problem in the function. Branches that two recordings reached do not add
up to it ([ADR 0058](https://github.com/kibertoad/refurbished-dinosaurs-toolkit/blob/main/docs/decisions/0058-separate-lift-recordings.md)).

The provenance file gets a `lift_recordings` line with the names, when a config has one. The report
`GAME_DIR/lift/reports/<file>.combined.tsv` has, per function that is not `excluded`, the recordings with
cases and their number, the sums of the cases, the branch outcomes that some recording and no
recording reached, the indirect jumps, and where the body did not decode to its end. A function with
an indirect jump or a decode problem can have paths that the outcomes do not list, so the printed count
of functions with every branch outcome reached leaves it out. `inventory` replaces all the states, so
give it the config of every recording. It names the other recordings of the same build and SHA-256 that
it finds in `GAME_DIR` and left out, and says which of them have no full check since their last `record`.
Two builds that share an inventory file share the combined report too, which is about the build that
`inventory` ran for last.

## The config

One JSON file per executable, or per recording of it, kept in the restoration. The checker refuses to start a program
whose SHA-256 is not the config's.

| Field | Meaning |
|---|---|
| `build` | The build ID, such as `BLD-CD-EN-1.0`. |
| `inventoryFile` | The inventory's path under `coverage/<build>/` without `.tsv`, such as `@CD/GAME.EXE`. |
| `recording` | The name of this recording, for a program with several: lower-case letters, digits and hyphens. |
| `sha256` | The SHA-256 of the program the inventory covers, in lower-case hex: `checkedProgram`, or `startProgram` without one. |
| `inventoryLoadSegment` | The segment, in hex, that the inventory's MZ notation loads the image at (Ghidra's default is `1000`). |
| `driveC.foldersFrom` | A folder of `GAME_DIR` whose subfolders are copied to C:. |
| `driveC.skipFolders` | Subfolders of `foldersFrom` that are not copied. |
| `driveC.files` | Single files copied to C:, `from` relative to `GAME_DIR`, `to` relative to C:. |
| `driveC.installationTo` | Where the `--installed` folder goes on C:. |
| `driveC.installationFiles` | Files copied from inside the installation, `from` relative to it, `to` relative to C:. |
| `startProgram` | The program to start, relative to C:. |
| `checkedProgram` | The program the inventory covers, relative to C:, when `startProgram` starts it through DOS (`INT 21h`, `AH=4Bh`). It must be an EXE on C:. |
| `startProgramSha256` | The SHA-256 of `startProgram`, required with `checkedProgram`. |
| `cdDrive` | The drive letter for the image given with `--cd`, from `D` to `Y`. Spice86 keeps `COMMAND.COM` and its other own programs on Z:. `startProgram` must not be a batch file then, since Spice86 runs its first commands before a CD can be mounted. |
| `spice86Arguments` | Spice86 options added to the ones the checker always gives, such as `["--SbType", "Sb16"]`. |
| `instructionTimeScale` | Emulated cycles per emulated second (default 20,000,000). |
| `clockStartTime` | The emulated clock's start, so the dates the program reads repeat (default `1995-06-01T12:00:00Z`). |
| `stopAfterCycles` | The cycle at which the record run ends. |
| `casesPerFunction` | Cases kept per function (default 8). |
| `input` | The input script: steps with a `cycle` and one of `key` (a Spice86 `PcKeyboardKey` name), `mouseMove` (x and y as shares of the screen) or `mouseButton` (`Left`, `Right` or `Middle`), with `pressed`; or a `frame` name for `--frames`. |
| `cycleLimitPerCase` | Emulated cycles one copy of a case may run before it counts as not returning. |
| `cycleLimitPerCaseBasis` | Where that value comes from: a measurement, such as the longest agreeing copy of an earlier check, or why there is none yet. |

## What it does not compare

While any of these gaps stands, `inventory` writes no function as `verified`, whatever its cases
show, and prints the list:

- memory writes are compared by byte, so the width of a write is not compared;
- case snapshots omit VGA, DMA, Sound Blaster, the mouse and XMS drivers, queued CD audio, and
  DOS state beyond the open files. A function that allocates XMS memory can disagree with correct
  lifted code if the previous copy changed that state;
- changes to CD-ROM device state at return are outside the comparison;
- file contents on C: are not put back to the recorded call's state: the check starts from a new
  copy of the run's C: folder, and a file one copy writes stays written for the copies after it.

Branch coverage comes from the original's copy only: the checker does not read the branch probes
Spice86 prints in the generated code.

Spice86 keeps the instructions it has parsed when a program maps another EMS page over them, so a
program that runs code from the page frame can run the code of the page that was mapped before, in
`record` as well as in `check`. The `replay` column of `cases.tsv` can then say that the original's
copy differs from the recording.

A function that Spice86 generates as a later entry of another function's method has no method of its
own name, and `inventory` writes it as `none`.

With a `checkedProgram`, one case of a wrong `lifted` is possible: a function the checked program
reaches only by a jump, at an address where another program of the run has a method that no call
leads to. Spice86's manifest does not say which program an instruction came from. A case of such a
function that returns shows as disagreeing in the reports.

## Building from source

The build needs a checkout of Spice86 at the commit `Spice86.props` pins, and refuses any other
commit. `checkout-spice86.sh` makes one:

```sh
sh packages/lift-checker/checkout-spice86.sh <checkout>
dotnet build packages/lift-checker/LiftChecker.slnx -p:Spice86Root=<checkout>
dotnet test --project packages/lift-checker/tests/RefurbishedDinosaurs.LiftChecker.Tests.csproj -p:Spice86Root=<checkout>
```

Keep the checkout outside this repository, so that Spice86's projects do not pick up the toolkit's
build settings. The tests record and check a synthetic program, assembled in
`tests/SyntheticProgram.cs`, in the pinned Spice86. To update to a new
[Spice86 Development Build](https://github.com/OpenRakis/Spice86/releases/tag/latest), resolve its
`latest` tag to a full commit SHA and set `Spice86Commit` in `Spice86.props`. Check out that commit,
run the tests, and release the checker. The pin keeps builds reproducible when Spice86 moves
the tag to the next development release.

## Output to keep

None in the run folder. `--work` can be deleted after a run; the cases, generated code and reports
in `GAME_DIR/lift/` are the results.
