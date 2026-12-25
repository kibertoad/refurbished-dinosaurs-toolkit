"""Read-only bounded x86 evidence reports. Keep configs and reports in GAME_DIR, uncommitted."""
import json
import sys
from pathlib import Path

import pypcode

from . import PREPARED_PROTOCOL
from .x86.image import CAPSTONE_VERSION

CONFIG_LIMIT = 1024 * 1024
PREPARED_CONFIG_LIMIT = 16 * 1024 * 1024
# The header names the decoder and instruction semantics that actually ran, not the pins in pyproject.toml.
DECODER = f"capstone {CAPSTONE_VERSION or 'without distribution metadata'}"
INSTRUCTION_SEMANTICS = f"pypcode {pypcode.__version__} (Ghidra SLEIGH x86)"
USAGE = ("Usage: scientific-method-engine <scan-index|operand|operand-candidates|target|bounds|owner|callees|reach|trace|uses|arguments|"
         "effects|returns|memory|incoming|inventory-check|call-order|guards|allocation|dispatch> <config.json|->\n"
         "effects includes ordered path writes/calls and local restoration witnesses; transactionality remains unestablished.\n"
         "callees compares its edges with an ExportCallEdges.java export given as ghidraCallEdges;\n"
         "each row it compares fall-through at carries the engine's side as engineReadsOn;\n"
         "agreed is false where Ghidra ends the function at an instruction the engine reads past (ghidraEndsFunction),\n"
         "continues past one the engine stops at (ghidraContinues),\n"
         "or continues at another address than the next instruction (ghidraFallsThroughElsewhere).\n"
         "reach lists the target sites the starts reach over resolved calls and jumps, with the fewest-call chain\n"
         "and the routines every read route passes, and the starts each target is reached from (reachedFrom),\n"
         "and lists every reached transfer it could not resolve;\n"
         "a leaves routine is reached but not read, and its reason is repeated in the report;\n"
         "a call to a noReturn routine, a noReturn call and a noReturn interrupt do not continue at the next\n"
         "instruction, a noReturn routine with a return, or a jump into a returning leaf, on its own read paths\n"
         "is reported contradicted, and a noReturn call lists its targets' return sites and is never contradicted;\n"
         "stops cut this query's walk and claim nothing about the build: a stops routine is reached but not read\n"
         "and a call to it does not continue at the next instruction, a stops site is decoded and nothing after it\n"
         "is followed, and each is repeated with its reason and where it cut the walk, not checked or assumed;\n"
         "the noReturn check reads past the stops, and returnCheckGaps lists what it could not read there;\n"
         "indirectCalls declares the targets of a computed call as a table read from the build or a list,\n"
         "and the walk calls each of them; one not declared exhaustive stays unresolved; outside names where the\n"
         "call leaves the image (a saved vector, an interrupt's returned pointer or a description), which is not\n"
         "read and is grouped in outsideTransfers, and an exhaustive empty targets list says the call never runs;\n"
         "an exhaustive indirectJumps or indirectCalls table can leave out count and give bound {routine}:\n"
         "the engine derives its rows from a value-range analysis of that routine and lists the derivation,\n"
         "a count it cannot prove leaves the site unresolved with its reasons, a declared count larger than\n"
         "the proven one is refused, and a walk edge that enters the routine other than at its start is a gap;\n"
         "controls are call sites the walk must reach and resolve, instructionControls sites it must decode,\n"
         "and a failed control fails the report saying whether it was reached;\n"
         "decodedRanges true lists every instruction the walk decoded as half-open ranges with their routine;\n"
         "argumentBranches (true or trace budgets) traces each chain link's routine from its entry to the link's\n"
         "call site, and the target's routine from its entry to the target, and lists the branches whose condition\n"
         "reads the routine's own stack arguments, with the offsets above its entry SP, the directions taken and\n"
         "whether every path was read;\n"
         "spans lists, for each { first, last }, the transfers landing after first and at or before last from\n"
         "outside first..last-1: entries from decoded instructions and starts, candidates from every other byte\n"
         "of declared code with where their source lies, and whether the walk falls through from first to last.\n"
         "startRoutes true gives each reached target, for each start it is reached from, the fewest calls and the\n"
         "routines every read route from that start passes.\n"
         "inventory-check places every resolved direct call target in the notation of the function inventory TSV\n"
         "that inventory names and lists each target no row starts at: inside another row's body or outside every row,\n"
         "with one calling site, near or far, and whether an entry-path call, a contested one or only raw bytes call it;\n"
         "a target inside an instruction the entry-path walk established from another start names it as insideInstruction.\n"
         "It lists each row whose start lies inside an instruction the walk established (rowStarts), with the\n"
         "routine the walk read it in, and each row start at or inside an instruction of an overlap the walk left\n"
         "unresolved, with the instructions it overlaps; a row start in bytes the walk did not decode is counted, not placed.\n"
         "noReturn takes reach's declarations: the walk stops at a call to a declared routine, at a declared call\n"
         "and at a declared interrupt, a declared routine with a return on its own read paths is reported contradicted, and\n"
         "rowsPastNoReturn lists each row whose body continues past such a call or interrupt.\n"
         "indirectCalls takes reach's declarations: each declared target of a reached computed call is a call target.\n"
         "uses matches accesses whose footprint intersects query offset..offset+width; its rawCandidates give each unreached\n"
         "operand's encoded displacement, width, access, segment register and intersection, and never count as uses.\n"
         "trace, arguments, effects, returns, guards, memory and allocation check relationalControls:\n"
         "a violated control fails the report; an undecided one is reported and never counts as held.\n"
         "A lastWriter control with an address inspects that memory at its checkpoint anchors without a read.\n"
         "entryFrame {from} starts an entry inside the function at from, in the frame a trace from there observed.\n"
         "Declared table continuations are separate conditional paths that spend continuationBudget\n"
         "(paths, totalSteps, maxSteps, visitLimit, stringIterations); ordinary computed transfers remain stopped.\n"
         "Port accesses and interrupts are hardware-boundary events; portInputs supplies port reads as assumptions.\n"
         "volatileMemory lists memory hardware or an interrupt may change (segment, offset, bytes, evidence);\n"
         "each read of a declared byte reads its own term, cause declared volatile.\n"
         "A callModels entry at an INT n site (real mode) returns past the interrupt under its cases (leavesFlags: true\n"
         "keeps the interrupt's FLAGS word on the stack); other interrupts stop.\n"
         "callModels[].preservesMemory keeps explicit, bounded pre-call byte scopes across a modeled call; other memory stays unknown.\n"
         "A scope needs a concrete segment; its base may be symbolic, such as BP in an entryFrame query.\n"
         "Each traced path's loops record lists restart edges and what changed between iterations (loopIterationLimit).\n"
         "       scientific-method-engine ghidra-scripts\n"
         "       scientific-method-engine ghidra-patch <Ghidra release> <new directory>")


def ghidra_scripts():
    """The directory to pass to Ghidra's analyzeHeadless -scriptPath."""
    return Path(__file__).resolve().parent / "ghidra"


def _read_config_text(path):
    # Windows PowerShell 5.1 writes a UTF-8 byte order mark with -Encoding utf8 and UTF-16 by default.
    # The reader's readConfigText in report.ts applies the same rules with the same messages.
    data = path.read_bytes()
    if data[:4] in (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff"):
        raise ValueError(f"Config {path} is UTF-32 text; save it as UTF-8")
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        raise ValueError(f"Config {path} is UTF-16 text; save it as UTF-8")
    try:
        # utf-8-sig drops one leading byte order mark.
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError(f"Config {path} is not valid UTF-8; save it as UTF-8") from None
    if text.startswith("\ufeff"):
        raise ValueError(f"Config {path} starts with more than one byte order mark; save it as UTF-8 with at most one")
    return text


def main(argv):
    """Run one command (``argv`` excludes the program name) and print its JSON report."""
    from .x86.image import read_source
    from .x86.reports import run_report
    if argv == ["ghidra-scripts"]:
        print(ghidra_scripts())
        return
    if argv[:1] == ["ghidra-patch"] and len(argv) == 3:
        from .ghidra_patch import patch_ghidra
        print(patch_ghidra(argv[1], argv[2]))
        return
    if len(argv) != 2:
        raise ValueError(USAGE)
    command, config_path = argv
    reject_derived = False
    if config_path == "-":
        # The reader caps its input at 1 MiB, then adds every source relocation.
        limit, label = PREPARED_CONFIG_LIMIT, "Prepared config exceeds 16 MiB"
        # The reader writes UTF-8. sys.stdin decodes with the locale's encoding (cp1252 on Windows), which
        # would garble a non-ASCII source path or evidence string, so the bytes are decoded here.
        data = sys.stdin.buffer.read(limit + 1)
        if len(data) > limit:
            raise ValueError(label)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("Prepared config is not valid UTF-8") from None
        base = Path.cwd()
    else:
        limit, label = CONFIG_LIMIT, "Config exceeds 1 MiB"
        path = Path(config_path).resolve()
        if path.stat().st_size > limit:
            raise ValueError(label)
        text, base = _read_config_text(path), path.parent
        reject_derived = True
    if len(text.encode("utf-8")) > limit:
        raise ValueError(label)
    config = json.loads(text)
    if not isinstance(config, dict):
        raise ValueError("Config must be an object")
    if reject_derived and "overlayExports" in config:
        # Only the reader's MZ/FBOV loader (stdin mode) derives overlay exports from source tables.
        raise ValueError("overlayExports is source-derived and cannot be supplied")
    if config_path == "-":
        protocol = config.pop("preparedProtocol", None)
        if protocol != PREPARED_PROTOCOL:
            raise ValueError(f"Reader sent prepared config protocol {protocol}; this engine reads protocol "
                             f"{PREPARED_PROTOCOL}. Install matching @scientific-method/executable-reader and "
                             "scientific-method-engine releases.")
    elif "preparedProtocol" in config:
        raise ValueError("preparedProtocol is set by the reader and cannot be supplied")
    if "inventory" in config:
        inventory = config["inventory"]
        if not isinstance(inventory, str) or not inventory:
            raise ValueError("inventory must name a function inventory TSV file")
        if config_path == "-" and not Path(inventory).is_absolute():
            # The reader resolves inventory against the config's directory; one that does not would send it unresolved.
            raise ValueError("The reader sent a relative inventory path; install a matching @scientific-method/executable-reader")
        config["inventory"] = str(Path(base).absolute() / inventory)
    data, identity = read_source(config, base)
    result = run_report(data, config, command)
    report = {"schema": "bounded-x86-v1", "decoder": DECODER, "instructionSemantics": INSTRUCTION_SEMANTICS,
              "sourceIdentity": identity, "status": "Conditional static report; never promotes an evidence entry", **result}
    # The reader parses the prepared path's output and prints it indented itself, so the pipe carries
    # compact JSON and stays within the reader's output cap. A config file run prints for people.
    print(json.dumps(report, separators=(",", ":")) if config_path == "-" else json.dumps(report, indent=2))


def run():
    """Entry point of the ``scientific-method-engine`` command; exits with 1 on any error."""
    # The reader decodes this process's stderr as UTF-8; the locale's encoding (cp1252 on Windows) would
    # garble a non-ASCII path in an error message.
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    try:
        main(sys.argv[1:])
    except (ValueError, TypeError, KeyError, OSError, ImportError) as error:
        print("Evidence report: " + str(error), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    run()
