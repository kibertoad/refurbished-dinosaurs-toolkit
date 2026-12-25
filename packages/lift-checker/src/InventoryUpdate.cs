namespace RefurbishedDinosaurs.LiftChecker;

using System.Globalization;
using System.Text.Json;

/// <summary>
/// Writes lift states from the checker's report into the inventory, and the revisions the states
/// were checked with, which the check wrote into its summary, into the inventory's provenance file.
/// </summary>
internal static class InventoryUpdate {
    /// <summary>
    /// Parts of the protocol's comparison this checker does not make. While any is listed, no
    /// function is written as verified, whatever its cases show.
    /// </summary>
    public static readonly string[] ComparisonGaps = [
        "memory writes are compared by byte, so the width of a write is not compared",
        "device state Spice86 keeps in C# objects other than the PIC, the PIT and the EMS driver (VGA, DMA, Sound Blaster, mouse driver, XMS driver, CD drive, DOS beyond its open files) is not put back to the recorded call's state",
        "file contents on C: are not put back to the recorded call's state: the check starts from a new copy of the run's C: folder, and a file one copy writes stays written for the copies after it",
    ];

    private const string ReachedColumn = "reached outcomes";

    /// <summary>
    /// Combines the last full checks of <paramref name="configs"/>, which are recordings of one program,
    /// writes the states, and writes what the recordings add up to into <see cref="LiftPaths.CombinedReport"/>.
    /// </summary>
    public static void Run(IReadOnlyList<LiftConfig> configs, LiftPaths paths, TextWriter output) {
        LiftConfig config = configs[0];
        RequireOneProgram(configs);
        List<Recording> recordings = [.. configs.Select(each => ReadRecording(each, paths))];
        (string Generator, string Checker, string Harness) revisions = recordings[0].Revisions;
        if (recordings.Find(recording => recording.Revisions != revisions) is { } other) {
            throw new InvalidDataException(
                $"the recordings {recordings[0].Name} and {other.Name} were made or checked with different versions of the checker: run record and check again for all of them");
        }
        Inventory inventory = Inventory.Load(paths.InventoryPath(config));
        string provenancePath = paths.ProvenancePath(config);
        // Read before the inventory is written, so a missing file leaves the states as they were.
        string[] provenance = File.ReadAllLines(provenancePath);
        List<string> left = LeftOut(configs, paths);
        Dictionary<string, int> counts = [];
        List<CombinedFunction> functions = [];
        foreach (InventoryRow row in inventory.Rows) {
            if (row.Lift == "excluded") {
                continue;
            }
            // The check writes a row for every function of the inventory, so a missing one was added since.
            List<(string Name, string[] Report)> reports = [.. recordings.Select(recording => (recording.Name,
                recording.Functions.GetValueOrDefault(row.Start)
                    ?? throw new InvalidDataException($"{recording.ReportPath} has no row for {row.Start}: run check again")))];
            functions.Add(CombinedFunction.Of(row.Start, reports));
            (string state, string reason) = Decide([.. reports.Select(pair => pair.Report)]);
            row.Lift = state;
            row.LiftReason = reason;
            counts[state] = counts.GetValueOrDefault(state) + 1;
        }
        CombinedFunction.Write(paths.CombinedReport(config), functions);
        inventory.Save();
        WriteProvenance(provenancePath, provenance, revisions, configs);
        output.WriteLine(string.Join(", ", counts.OrderBy(pair => pair.Key).Select(pair => $"{pair.Key} {pair.Value}")));
        CombinedFunction[] withCases = [.. functions.Where(function => function.Cases > 0)];
        output.WriteLine(string.Create(CultureInfo.InvariantCulture,
            $"recordings {string.Join(", ", recordings.Select(recording => recording.Name))}: functions with cases {withCases.Length}, all cases agree {withCases.Count(function => function.Agreeing == function.Cases)}, some case disagrees {withCases.Count(function => function.Disagreeing > 0)}, original failed {withCases.Count(function => function.OriginalFailures > 0)}, every branch outcome reached by some recording {withCases.Count(function => function.FullyCovered)}"));
        if (left.Count > 0) {
            output.WriteLine($"not combined, because no --config names them: {string.Join(", ", left)}");
        }
        if (ComparisonGaps.Length > 0) {
            output.WriteLine("no function is written as verified while the comparison leaves out: " + string.Join("; ", ComparisonGaps));
        }
    }

    /// <summary>Refuses configs that are not different recordings of the same program.</summary>
    private static void RequireOneProgram(IReadOnlyList<LiftConfig> configs) {
        LiftConfig first = configs[0];
        foreach (LiftConfig config in configs.Skip(1)) {
            if ((config.Build, config.InventoryFile, config.Sha256) != (first.Build, first.InventoryFile, first.Sha256)) {
                throw new InvalidDataException(
                    $"the configs are about different programs: {first.InventoryFile} of {first.Build} with SHA-256 {first.Sha256}, and {config.InventoryFile} of {config.Build} with {config.Sha256}");
            }
        }
        if (configs.GroupBy(config => config.Recording).FirstOrDefault(group => group.Count() > 1) is { } twice) {
            throw new InvalidDataException(twice.Key is null
                ? "two configs have no recording name, so the second one's record and check replaced the first one's: give each a recording"
                : $"two configs have the recording name {twice.Key}");
        }
    }

    /// <summary>
    /// The recordings of the same program that no config named: those with a full check, and those recorded
    /// and not checked since. A recording of another build that shares the inventory file is not one.
    /// </summary>
    private static List<string> LeftOut(IReadOnlyList<LiftConfig> configs, LiftPaths paths) {
        LiftConfig config = configs[0];
        string key = config.ProgramKey;
        HashSet<string> named = [.. configs.Select(each => each.FileKey)];
        string reports = Path.GetDirectoryName(paths.Reports(config))!;
        string generated = Path.GetDirectoryName(paths.Generated(config))!;
        List<string> result = [];
        foreach (string name in new[] { reports, generated }.Where(Directory.Exists).SelectMany(Directory.GetDirectories)
            .Select(folder => Path.GetFileName(folder)!).Distinct().Order(StringComparer.Ordinal)) {
            if (named.Contains(name) || (name != key && !name.StartsWith(key + "@", StringComparison.Ordinal))) {
                continue;
            }
            string summary = Path.Join(reports, name, "summary.json");
            string provenance = Path.Join(generated, name, Revisions.GeneratedProvenanceFile);
            string label = name == key ? LiftConfig.UnnamedLabel : name[(key.Length + 1)..];
            if (File.Exists(summary)) {
                if (IsOfProgram(summary, config)) {
                    result.Add(label);
                }
            } else if (File.Exists(provenance) && IsOfProgram(provenance, config)) {
                result.Add(label + " (not checked since its record)");
            }
        }
        return result;
    }

    /// <summary>
    /// Whether a summary or a generated folder's provenance names the config's program. A file that does
    /// not say counts, so that its recording is named and not passed over.
    /// </summary>
    private static bool IsOfProgram(string path, LiftConfig config) {
        try {
            using JsonDocument document = JsonDocument.Parse(File.ReadAllText(path));
            bool Matches(string name, string expected) =>
                !document.RootElement.TryGetProperty(name, out JsonElement value) || value.ValueEquals(expected);
            return Matches("build", config.Build) && Matches("sha256", config.Sha256);
        } catch (Exception exception) when (exception is JsonException or InvalidOperationException) {
            return true;
        }
    }

    private static Recording ReadRecording(LiftConfig config, LiftPaths paths) {
        string summaryPath = Path.Join(paths.Reports(config), "summary.json");
        if (!File.Exists(summaryPath)) {
            throw new InvalidDataException(
                $"{summaryPath} is missing, so the recording {config.RecordingLabel} has no full check since its last record: run check with its config, without --function");
        }
        (string, string, string) revisions = ReadRevisions(summaryPath, config);
        string reportPath = Path.Join(paths.Reports(config), "functions.tsv");
        string[] lines = File.ReadAllLines(reportPath);
        if (lines.Length == 0 || !lines[0].EndsWith("\t" + ReachedColumn, StringComparison.Ordinal)) {
            throw new InvalidDataException($"{reportPath} has no column '{ReachedColumn}': run check again");
        }
        return new Recording(config.RecordingLabel, reportPath, revisions, lines
            .Skip(1)
            .Where(line => line.Length > 0)
            .Select(line => line.Split('\t'))
            .ToDictionary(columns => columns[0]));
    }

    /// <summary>The last full check of one recording.</summary>
    private sealed record Recording(
        string Name, string ReportPath, (string Generator, string Checker, string Harness) Revisions, Dictionary<string, string[]> Functions);

    /// <summary>The generator, checker and harness revisions a full check wrote into its summary.</summary>
    private static (string Generator, string Checker, string Harness) ReadRevisions(string summaryPath, LiftConfig config) {
        using JsonDocument summary = JsonDocument.Parse(File.ReadAllText(summaryPath));
        string Read(string name) =>
            summary.RootElement.TryGetProperty(name, out JsonElement value) && value.GetString() is { Length: > 0 } text
                ? text
                : throw new InvalidDataException($"{summaryPath} has no {name}: run check again");
        (string, string, string) revisions = (Read("generator"), Read("checker"), Read("harness"));
        GeneratedProvenance.RequireSameProgram(summaryPath, Read("build"), Read("sha256"), config, "record and check");
        return revisions;
    }

    /// <summary>
    /// The state of a function from its rows in the reports of all recordings. Each recording has its own
    /// generated code, with only the paths that recording took. So branches that two recordings reached do
    /// not add up: a function is verified only when the code of one recording was checked on every branch
    /// outcome that any recording lists, and no recording has a case that disagrees. A program can change its
    /// own code, so another recording can list a branch, an indirect jump or a decode problem that the
    /// checked one does not, and then the checked code is not all of the function.
    /// </summary>
    internal static (string State, string Reason) Decide(IReadOnlyList<string[]> reports) => Decide(reports, ComparisonGaps.Length > 0);

    /// <summary>As <see cref="Decide(IReadOnlyList{string[]})"/>, with or without a gap in the comparison.</summary>
    internal static (string State, string Reason) Decide(IReadOnlyList<string[]> reports, bool hasGaps) {
        string[][] generated = [.. reports.Where(report => report[1].Length > 0)];
        if (generated.Length == 0) {
            return ("none", "");
        }
        if (generated.Any(report => Number(report[5]) > 0)) {
            return ("stuck", "the harness could not run the original's code of a recorded case as the run did: it did not return, or it read ports more often than the recorded call, as when the call waits for a hardware interrupt, whose delivery the check holds");
        }
        bool allAgree = generated.All(report => Number(report[3]) == Number(report[2]));
        bool allDecoded = generated.All(report => report[9].Length == 0 && report[10].Length == 0);
        HashSet<string> outcomes = [.. generated.SelectMany(report => Outcomes(report[8]).Concat(Outcomes(report[16])))];
        if (allAgree && allDecoded && generated.Any(report => ReachedAll(report, outcomes)) && !hasGaps) {
            return ("verified", "");
        }
        return ("lifted", "");
    }

    /// <summary>Whether the cases of one recording reached its own branch outcomes and all of <paramref name="outcomes"/>.</summary>
    private static bool ReachedAll(string[] report, HashSet<string> outcomes) =>
        Number(report[2]) > 0 && Number(report[7]) == Number(report[6]) && outcomes.IsSubsetOf(Outcomes(report[16]));

    private static string[] Outcomes(string column) => column.Split(' ', StringSplitOptions.RemoveEmptyEntries);

    private static int Number(string text) => int.Parse(text, CultureInfo.InvariantCulture);

    private static void WriteProvenance(
        string path, string[] existing, (string Generator, string Checker, string Harness) revisions, IReadOnlyList<LiftConfig> configs) {
        List<string> lines = existing
            .Where(line => !line.StartsWith("lift_", StringComparison.Ordinal))
            .ToList();
        lines.Add($"lift_generator\t{revisions.Generator}");
        lines.Add($"lift_checker\t{revisions.Checker}");
        lines.Add($"lift_harness\t{revisions.Harness}");
        if (configs.Any(config => config.Recording is not null)) {
            lines.Add($"lift_recordings\t{string.Join(' ', configs.Select(config => config.RecordingLabel))}");
        }
        File.WriteAllText(path, string.Join("\n", lines) + "\n");
    }
}

/// <summary>What the cases of all recordings of one function add up to.</summary>
internal sealed class CombinedFunction {
    public required string Start { get; init; }

    /// <summary>The recordings with cases that were checked, each with its count.</summary>
    public required string Recordings { get; init; }
    public required int Cases { get; init; }
    public required int Agreeing { get; init; }
    public required int Disagreeing { get; init; }
    public required int OriginalFailures { get; init; }
    public required int Reached { get; init; }

    /// <summary>The branch outcomes that no recording reached.</summary>
    public required IReadOnlyList<string> Unreached { get; init; }

    /// <summary>The indirect jumps in the body, whose targets are not in the branch outcomes.</summary>
    public required IReadOnlyList<string> IndirectJumps { get; init; }

    /// <summary>Where the body did not decode to its end, so that branches can be missing, by recording.</summary>
    public required IReadOnlyList<string> DecodeProblems { get; init; }

    /// <summary>Whether the listed branch outcomes are all there are, and some recording reached each.</summary>
    public bool FullyCovered => Unreached.Count == 0 && IndirectJumps.Count == 0 && DecodeProblems.Count == 0;

    public static CombinedFunction Of(string start, IReadOnlyList<(string Name, string[] Report)> reports) {
        int Sum(int column) => reports.Sum(pair => int.Parse(pair.Report[column], CultureInfo.InvariantCulture));
        IEnumerable<string> Addresses(int column) =>
            reports.SelectMany(pair => pair.Report[column].Split(' ', StringSplitOptions.RemoveEmptyEntries));
        // A program can change its own code, so one recording can have a branch that another does not.
        HashSet<string> reached = [.. Addresses(16)];
        return new CombinedFunction {
            Start = start,
            Recordings = string.Join(' ', reports.Where(pair => pair.Report[2] != "0").Select(pair => $"{pair.Name}:{pair.Report[2]}")),
            Cases = Sum(2),
            Agreeing = Sum(3),
            Disagreeing = Sum(4),
            OriginalFailures = Sum(5),
            Reached = reached.Count,
            Unreached = [.. Addresses(8).Distinct().Where(outcome => !reached.Contains(outcome)).Order(StringComparer.Ordinal)],
            IndirectJumps = [.. Addresses(9).Distinct().Order(StringComparer.Ordinal)],
            DecodeProblems = [.. reports.Where(pair => pair.Report[10].Length > 0).Select(pair => $"{pair.Name}: {pair.Report[10]}")],
        };
    }

    public static void Write(string path, IEnumerable<CombinedFunction> functions) {
        IEnumerable<string> lines = functions.Select(function => string.Create(CultureInfo.InvariantCulture,
            $"{function.Start}\t{function.Recordings}\t{function.Cases}\t{function.Agreeing}\t{function.Disagreeing}\t{function.OriginalFailures}\t{function.Reached + function.Unreached.Count}\t{function.Reached}\t{string.Join(' ', function.Unreached)}\t{string.Join(' ', function.IndirectJumps)}\t{string.Join("; ", function.DecodeProblems)}"));
        File.WriteAllText(path, string.Join("\n", lines.Prepend("start\trecordings\tcases\tagree\tdisagree\toriginal failures\tbranch outcomes\treached\tunreached\tindirect jumps\tdecode problem")) + "\n");
    }
}
