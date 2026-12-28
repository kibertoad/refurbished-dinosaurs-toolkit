namespace RefurbishedDinosaurs.LiftChecker;

using System.Globalization;
using System.Text;
using System.Text.Json;

using Microsoft.Extensions.Logging.Abstractions;

using Spice86.Core.Emulator.Function;
using Spice86.Core.Emulator.ReverseEngineer;
using Spice86.Core.Emulator.VM;
using Spice86.Shared.Emulator.Memory;

/// <summary>The check of one function over all its cases.</summary>
internal sealed class FunctionReport {
    public required string Start { get; init; }
    public string Method { get; set; } = "";
    public int Cases { get; set; }
    public int Agreeing { get; set; }
    public int Disagreeing { get; set; }

    /// <summary>Cases whose original copy did not return or failed: a harness problem, never a lift result.</summary>
    public int OriginalFailures { get; set; }

    public int BranchOutcomes { get; set; }
    public int ReachedOutcomes { get; set; }
    public List<string> Reached { get; } = [];
    public List<string> Unreached { get; } = [];
    public List<string> IndirectJumps { get; } = [];
    public string? DecodeProblem { get; set; }
    public string? FirstDifference { get; set; }
    public string? OriginalFailure { get; set; }

    /// <summary>Cases with differences in the frame region, which are notes.</summary>
    public int CasesWithNotes { get; set; }
    public string? FirstNote { get; set; }

    /// <summary>The most cycles either copy of an agreeing case took.</summary>
    public long LongestAgreeingCopy { get; set; }

    public bool AllAgree => Cases > 0 && Agreeing == Cases;
    public bool FullyCovered => DecodeProblem is null && IndirectJumps.Count == 0 && ReachedOutcomes == BranchOutcomes;
}

/// <summary>
/// Checks each generated function against the original on the recorded cases, and writes the
/// reports to GAME_DIR/lift/reports/&lt;file&gt;/.
/// </summary>
internal sealed class Checker {
    private readonly LiftConfig _config;
    private readonly LiftPaths _paths;

    public Checker(LiftConfig config, LiftPaths paths) {
        _config = config;
        _paths = paths;
    }

    public void Run(string installed, string work, string? only, string? cdImage = null) {
        EmulatorSession.CheckCd(_config, cdImage);
        Inventory inventory = Inventory.Load(_paths.InventoryPath(_config));
        if (only is not null && inventory.Rows.All(row => row.Start != only)) {
            throw new ArgumentException($"{only} is not the start of a function in {inventory.Path}");
        }
        GeneratedProvenance provenance = Revisions.ReadGenerated(_paths.Generated(_config));
        GeneratedProvenance.RequireSameProgram(_paths.Generated(_config), provenance.Build, provenance.Sha256, _config, "record");
        if ((_config.CheckedProgram is null) != (provenance.LoadSegment is null || provenance.EnteredFunctions is null)) {
            throw new InvalidDataException(
                $"{_paths.Generated(_config)} was recorded with another checkedProgram setting than the config's: run record again");
        }
        // The record run's C: folder holds what the game wrote during that run; the check starts
        // from a new copy instead.
        string driveC = EmulatorSession.PrepareDriveC(_config, _paths.GameDir, installed, work, "check-c");
        Console.WriteLine("compiling the generated code");
        GeneratedCode code = GeneratedCode.Compile(_paths.Generated(_config));
        using EmulatorSession session = EmulatorSession.Create(_config, driveC, Path.Join(work, "check-dump"), cdImage);
        AddressMap map = session.Map ?? new AddressMap(_config.InventorySegment, Convert.ToUInt16(provenance.LoadSegment, 16));
        IReadOnlyDictionary<string, int[]>? entered = provenance.EnteredFunctions;
        Machine machine = session.Machine;
        PortTap tap = PortTap.Install(machine.IoPortDispatcher);
        CaseRunner runner = new(machine, tap, _config.CycleLimitPerCase,
            code.Functions.Select(function => (function.Segment, function.Offset)).ToHashSet(), code.RedirectedReturns);
        LiftHost.Current = runner;
        Dictionary<SegmentedAddress, FunctionInformation> informations = [];
        object overrides = Activator.CreateInstance(code.OverridesType,
            informations, machine, NullLogger.Instance, session.Configuration, session.Configuration.ProgramEntryPointSegment)!;
        CSharpOverrideHelper helper = (CSharpOverrideHelper)overrides;
        machine.CfgCpu.SignalEntry();

        Dictionary<long, GeneratedFunction> generatedByLinear = [];
        foreach (GeneratedFunction function in code.Functions) {
            generatedByLinear[map.ToInventoryLinear(function.Segment, function.Offset)] = function;
        }
        Dictionary<string, HashSet<uint>>? printed =
            _config.CheckedProgram is null ? null : GeneratedCode.PrintedInstructions(_paths.Generated(_config));
        List<FunctionReport> reports = [];
        StringBuilder caseLines = new("function\tcase\tresult\toriginal events\tlifted events\toriginal cycles\tlifted cycles\tfirst difference\tnotes\treplay\theld interrupts\n");
        foreach (InventoryRow row in inventory.Rows) {
            if (only is not null && row.Start != only) {
                continue;
            }
            (ushort segment, ushort offset) = row.StartAddress;
            FunctionReport report = new() { Start = row.Start };
            // Of several programs' code, only a method at the function's own segment and offset can be its
            // method, and only when the function ran: another program can have a method at the same address,
            // also under another segment.
            GeneratedFunction[] own = entered?.TryGetValue(row.Start, out int[]? ids) == true ? code.MethodsOf(map.ToRun(segment, offset), ids) : [];
            GeneratedFunction? generated = entered is null
                ? generatedByLinear.GetValueOrDefault((long)segment * 16 + offset)
                : own.FirstOrDefault();
            if (generated is not null) {
                report.Method = generated.Method;
            }
            string caseRoot = Path.Join(_paths.Cases(_config), Inventory.Key(row.Start));
            string[] caseDirectories = Directory.Exists(caseRoot)
                ? Directory.GetDirectories(caseRoot).OrderBy(path => int.Parse(Path.GetFileName(path), CultureInfo.InvariantCulture)).ToArray()
                : [];
            reports.Add(report);
            if (generated is null || caseDirectories.Length == 0) {
                continue;
            }
            (ushort runSegment, ushort runOffset) = map.ToRun(segment, offset);
            // Of several methods at one address, the generated code registers only one.
            Func<int, Action> entry = (entered is null
                    ? helper.FunctionInformations[new SegmentedAddress(generated.Segment, generated.Offset)].FunctionOverride
                    : GeneratedCode.EntryOf(helper, generated))
                ?? throw new InvalidOperationException($"{generated.Method} has no override");
            if (printed is not null) {
                // The method that picks the version of changed code goes on in the other methods.
                runner.OwnInstructions = [.. own.SelectMany(method => printed.GetValueOrDefault(method.Method) ?? [])];
            }
            HashSet<(ushort, bool)> reached = [];
            BranchMap? branches = null;
            foreach (string directory in caseDirectories) {
                CaseData data = CaseData.Load(directory);
                if (data.Devices?.Ems is not null && machine.Dos.Ems is null) {
                    throw new InvalidDataException(
                        $"{directory} was recorded with the EMS driver, which the config's spice86Arguments now turn off: run record again");
                }
                foreach (var drive in data.Devices?.CdRom?.Drives ?? []) {
                    if (!string.Equals(drive.DriveLetter.ToString(), _config.CdDrive, StringComparison.OrdinalIgnoreCase)) {
                        throw new InvalidDataException(
                            $"{directory} was recorded with CD-ROM drive {drive.DriveLetter}: mount the recorded image at that drive");
                    }
                }
                byte[] ram = CaseData.LoadRam(directory);
                if (branches is null) {
                    // Decode the body from the case's memory, the code as the run had it at the call;
                    // the machine still holds what the previous copy left.
                    runner.LoadRam(ram);
                    branches = DecodeBranches(runner, row, map);
                }
                report.Cases++;
                CaseOutcome outcome =
                    CheckCase(runner, data, ram, (runSegment, runOffset), entry, reached,
                        only is null ? null : Path.Join(_paths.Reports(_config), "trace", Inventory.Key(row.Start), Path.GetFileName(directory)));
                string difference = outcome.Difference;
                if (outcome.Notes.Count > 0) {
                    report.CasesWithNotes++;
                    report.FirstNote ??= $"case {Path.GetFileName(directory)}: {outcome.Notes[0]}";
                }
                if (outcome.Result is "agree" or "agree with notes") {
                    report.LongestAgreeingCopy = Math.Max(report.LongestAgreeingCopy, Math.Max(outcome.Original.Cycles, outcome.Lifted.Cycles));
                }
                switch (outcome.Result) {
                    case "agree":
                    case "agree with notes":
                        report.Agreeing++;
                        break;
                    case "original failed":
                        report.OriginalFailures++;
                        report.OriginalFailure ??= $"case {Path.GetFileName(directory)}: {difference}";
                        break;
                    default:
                        report.Disagreeing++;
                        report.FirstDifference ??= $"case {Path.GetFileName(directory)}: {difference}";
                        break;
                }
                caseLines.Append(CultureInfo.InvariantCulture,
                    $"{row.Start}\t{Path.GetFileName(directory)}\t{outcome.Result}\t{outcome.Original.EventCount}\t{outcome.Lifted.EventCount}\t" +
                    $"{outcome.Original.Cycles}\t{outcome.Lifted.Cycles}\t{difference}\t{string.Join(" | ", outcome.Notes)}\t{outcome.Replay}\t" +
                    $"{string.Join(" | ", outcome.Original.HeldInterrupts)}\n");
            }
            if (branches is not null) {
                FillCoverage(report, branches, reached, runSegment, map);
            }
            Console.WriteLine($"{row.Start} {report.Method}: {report.Agreeing}/{report.Cases} agree, branches {report.ReachedOutcomes}/{report.BranchOutcomes}"
                + (report.CasesWithNotes == 0 ? "" : $", {report.CasesWithNotes} with notes")
                + (report.FirstDifference is null ? "" : $", first difference {report.FirstDifference}"));
        }
        WriteReports(reports, caseLines.ToString(), only is not null, provenance);
    }

    private static BranchMap DecodeBranches(CaseRunner runner, InventoryRow row, AddressMap map) {
        return BranchMap.Decode(runner.Instructions, row.BodyRanges.Select(range => {
            (ushort segment, ushort start) = map.ToRun(range.Segment, range.Start);
            return (segment, start, range.End);
        }));
    }

    /// <summary>What one case gave.</summary>
    private sealed record CaseOutcome(string Result, string Difference, string Replay, CopyResult Original, CopyResult Lifted, List<string> Notes);

    private CaseOutcome CheckCase(
        CaseRunner runner, CaseData data, byte[] ram, (ushort, ushort) entry,
        Func<int, Action> generated, HashSet<(ushort, bool)> reached, string? trace) {
        if (_config.CdDrive is not null && data.Devices?.CdRom is null) {
            return new("original failed", "case has no CD-ROM snapshot. Run record again", "", new(), new(), []);
        }
        CopyResult original = runner.RunOriginal(data, ram, entry);
        // A case whose original copy failed is a harness failure whatever the lifted copy does, and
        // that copy would run to the same limits, so it is not run.
        bool originalRan = original.Failure is null && original.UnrecordedReadCount == 0;
        CopyResult lifted = new();
        if (originalRan) {
            lifted = runner.RunLifted(data, ram, entry, generated);
        }
        if (trace is not null) {
            Directory.CreateDirectory(Path.GetDirectoryName(trace)!);
            File.WriteAllLines(trace + ".original.txt", original.Events.Append($"exit {original.Exit} {original.Failure}"));
            File.WriteAllLines(trace + ".lifted.txt", lifted.Events.Append($"exit {lifted.Exit} {lifted.Failure}"));
        }
        string replay = original.Exit is { } exit && original.Failure is null
            ? Registers.Differences(data.Exit, exit, CaseRunner.FlagMask) is { Count: > 0 } replayDifferences
                ? "differs from the recording: " + string.Join(", ", replayDifferences)
                : "as recorded"
            : "";
        if ((original.FileRestoreProblem ?? lifted.FileRestoreProblem) is { } fileProblem) {
            replay += (replay.Length > 0 ? "; " : "") + fileProblem;
        }
        CaseOutcome Outcome(string result, string difference, List<string>? notes = null) =>
            new(result, difference, replay, original, lifted, notes ?? []);
        if (original.Failure is not null) {
            return Outcome("original failed", original.Failure);
        }
        if (original.UnrecordedReadCount > 0) {
            string interrupts = data.InterruptedByHardware
                ? "; the recorded call ran a hardware interrupt handler, and the check holds hardware interrupt delivery"
                : "";
            if (original.HeldInterrupts.Count > 0) {
                interrupts += "; held: " + string.Join(", ", original.HeldInterrupts);
            }
            return Outcome("original failed", $"the original's copy read ports more often than the recorded call ({original.UnrecordedReadCount} reads more){interrupts}");
        }
        foreach ((ushort, bool) outcome in original.Branches) {
            reached.Add(outcome);
        }
        if (lifted.Failure is not null) {
            return Outcome("disagree", "lifted copy failed: " + lifted.Failure);
        }
        Comparison comparison = new(data.Entry, Math.Min(original.LowestStack, lifted.LowestStack));
        bool truncated = original.EventCount > CopyResult.KeptEvents || lifted.EventCount > CopyResult.KeptEvents;
        if (truncated) {
            // The kept events stop at the same count in both copies, and a frame-region write only one
            // copy makes moves that point. So the logs are compared up to the last other event both
            // kept; the hash covers the other events of the whole copy, and the comparison of the
            // memory and the EMS pages at the end covers the later writes.
            (List<string> originalKept, List<string> liftedKept) = Comparison.CommonKeptEvents(original.Events, lifted.Events);
            comparison.CompareEvents(originalKept, liftedKept);
            // Frame-region writes are left out of the counts, so a frame difference stays a note as it
            // does in a copy that kept all its events.
            if (comparison.Difference is null && (original.OtherHash != lifted.OtherHash || original.OtherEvents != lifted.OtherEvents)) {
                return Outcome("disagree", $"after the first {CopyResult.KeptEvents} events: the interrupts, calls, jumps or port accesses differ (original {original.OtherEvents} in the whole copy, lifted {lifted.OtherEvents})", comparison.Notes);
            }
            if (comparison.Difference is null && original.WritesOutsideFrame != lifted.WritesOutsideFrame) {
                return Outcome("disagree", $"the original made {original.WritesOutsideFrame} memory writes outside the frame region and the lifted copy {lifted.WritesOutsideFrame}", comparison.Notes);
            }
        } else {
            comparison.CompareEvents(original.Events, lifted.Events);
        }
        if (comparison.Difference is null) {
            comparison.CompareMemory(original.FinalRam!, lifted.FinalRam!, frameOnlyAsNote: truncated);
        }
        if (truncated && comparison.Difference is null && original.FinalEms is { } originalEms && lifted.FinalEms is { } liftedEms) {
            comparison.CompareExpandedMemory(originalEms, liftedEms);
        }
        if (comparison.Difference is { } difference) {
            return Outcome("disagree", difference, comparison.Notes);
        }
        List<string> registers = Registers.Differences(original.Exit!, lifted.Exit!, CaseRunner.FlagMask);
        if (registers.Count > 0) {
            return Outcome("disagree", "at return (original/lifted): " + string.Join(", ", registers), comparison.Notes);
        }
        if (lifted.UnrecordedReadCount > 0) {
            return Outcome("disagree", $"the lifted copy read ports more often than the original ({lifted.UnrecordedReadCount} reads more, first {lifted.FirstUnrecordedRead})", comparison.Notes);
        }
        return Outcome(comparison.Notes.Count > 0 ? "agree with notes" : "agree", "", comparison.Notes);
    }

    private static void FillCoverage(FunctionReport report, BranchMap branches, HashSet<(ushort, bool)> reached, ushort runSegment, AddressMap map) {
        report.DecodeProblem = branches.DecodeProblem;
        (ushort inventorySegment, _) = map.ToInventory(runSegment, 0);
        foreach ((ushort offset, bool taken) in branches.Outcomes) {
            string outcome = $"{inventorySegment:X4}:{offset:X4}:{(taken ? "taken" : "not-taken")}";
            report.BranchOutcomes++;
            if (reached.Contains((offset, taken))) {
                report.ReachedOutcomes++;
                report.Reached.Add(outcome);
            } else {
                report.Unreached.Add(outcome);
            }
        }
        foreach (ushort offset in branches.IndirectJumps) {
            report.IndirectJumps.Add($"{inventorySegment:X4}:{offset:X4}");
        }
    }

    private void WriteReports(List<FunctionReport> reports, string caseLines, bool partial, GeneratedProvenance provenance) {
        string directory = _paths.Reports(_config);
        Directory.CreateDirectory(directory);
        string suffix = partial ? ".partial" : "";
        StringBuilder lines = new("start\tmethod\tcases\tagree\tdisagree\toriginal failures\tbranch outcomes\treached\tunreached\tindirect jumps\tdecode problem\tfirst difference\toriginal failure\tcases with notes\tfirst note\tlongest agreeing copy\treached outcomes\n");
        foreach (FunctionReport report in reports) {
            lines.Append(CultureInfo.InvariantCulture,
                $"{report.Start}\t{report.Method}\t{report.Cases}\t{report.Agreeing}\t{report.Disagreeing}\t{report.OriginalFailures}\t" +
                $"{report.BranchOutcomes}\t{report.ReachedOutcomes}\t{string.Join(' ', report.Unreached)}\t{string.Join(' ', report.IndirectJumps)}\t" +
                $"{report.DecodeProblem}\t{report.FirstDifference}\t{report.OriginalFailure}\t{report.CasesWithNotes}\t{report.FirstNote}\t{report.LongestAgreeingCopy}\t{string.Join(' ', report.Reached)}\n");
        }
        File.WriteAllText(Path.Join(directory, $"functions{suffix}.tsv"), lines.ToString());
        File.WriteAllText(Path.Join(directory, $"cases{suffix}.tsv"), caseLines);
        List<FunctionReport> checkedFunctions = reports.Where(report => report.Cases > 0).ToList();
        var summary = new {
            generator = provenance.Generator,
            checker = Revisions.Checker,
            harness = Revisions.Spice86,
            build = _config.Build,
            recording = _config.Recording,
            sha256 = _config.Sha256,
            functions = reports.Count,
            generated = reports.Count(report => report.Method.Length > 0),
            withCases = checkedFunctions.Count,
            cases = checkedFunctions.Sum(report => report.Cases),
            allCasesAgree = checkedFunctions.Count(report => report.AllAgree),
            someCaseDisagrees = checkedFunctions.Count(report => report.Disagreeing > 0),
            originalFailed = checkedFunctions.Count(report => report.OriginalFailures > 0),
            fullyCovered = checkedFunctions.Count(report => report.FullyCovered),
            agreeAndFullyCovered = checkedFunctions.Count(report => report.AllAgree && report.FullyCovered),
            withNotes = checkedFunctions.Count(report => report.CasesWithNotes > 0),
            longestAgreeingCopy = checkedFunctions.Count == 0 ? 0 : checkedFunctions.Max(report => report.LongestAgreeingCopy),
        };
        string json = JsonSerializer.Serialize(summary, Json.Options);
        File.WriteAllText(Path.Join(directory, $"summary{suffix}.json"), json);
        Console.WriteLine(json);
    }
}
