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

    public static void Run(LiftConfig config, LiftPaths paths, TextWriter output) {
        (string generator, string checker, string harness) = ReadRevisions(Path.Join(paths.Reports(config), "summary.json"), config);
        string reportPath = Path.Join(paths.Reports(config), "functions.tsv");
        Dictionary<string, string[]> reports = File.ReadAllLines(reportPath)
            .Skip(1)
            .Where(line => line.Length > 0)
            .Select(line => line.Split('\t'))
            .ToDictionary(columns => columns[0]);
        Inventory inventory = Inventory.Load(paths.InventoryPath(config));
        string provenancePath = paths.ProvenancePath(config);
        // Read before the inventory is written, so a missing file leaves the states as they were.
        string[] provenance = File.ReadAllLines(provenancePath);
        Dictionary<string, int> counts = [];
        foreach (InventoryRow row in inventory.Rows) {
            if (row.Lift == "excluded") {
                continue;
            }
            // The check writes a row for every function of the inventory, so a missing one was added since.
            string[] report = reports.GetValueOrDefault(row.Start)
                ?? throw new InvalidDataException($"{reportPath} has no row for {row.Start}: run check again");
            (string state, string reason) = Decide(report);
            row.Lift = state;
            row.LiftReason = reason;
            counts[state] = counts.GetValueOrDefault(state) + 1;
        }
        inventory.Save();
        WriteProvenance(provenancePath, provenance, generator, checker, harness);
        output.WriteLine(string.Join(", ", counts.OrderBy(pair => pair.Key).Select(pair => $"{pair.Key} {pair.Value}")));
        if (ComparisonGaps.Length > 0) {
            output.WriteLine("no function is written as verified while the comparison leaves out: " + string.Join("; ", ComparisonGaps));
        }
    }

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

    internal static (string State, string Reason) Decide(string[] report) {
        if (report[1].Length == 0) {
            return ("none", "");
        }
        int cases = Number(report[2]);
        int agree = Number(report[3]);
        int originalFailures = Number(report[5]);
        int outcomes = Number(report[6]);
        int reached = Number(report[7]);
        bool indirect = report[9].Length > 0;
        bool decodeProblem = report[10].Length > 0;
        if (originalFailures > 0) {
            return ("stuck", "the harness could not run the original's code of a recorded case as the run did: it did not return, or it read ports more often than the recorded call, as when the call waits for a hardware interrupt, whose delivery the check holds");
        }
        bool verified = cases > 0 && agree == cases && reached == outcomes && !indirect && !decodeProblem;
        if (verified && ComparisonGaps.Length == 0) {
            return ("verified", "");
        }
        return ("lifted", "");
    }

    private static int Number(string text) => int.Parse(text, CultureInfo.InvariantCulture);

    private static void WriteProvenance(string path, string[] existing, string generator, string checker, string harness) {
        List<string> lines = existing
            .Where(line => !line.StartsWith("lift_", StringComparison.Ordinal))
            .ToList();
        lines.Add($"lift_generator\t{generator}");
        lines.Add($"lift_checker\t{checker}");
        lines.Add($"lift_harness\t{harness}");
        File.WriteAllText(path, string.Join("\n", lines) + "\n");
    }
}
