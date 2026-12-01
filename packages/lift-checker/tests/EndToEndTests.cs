namespace RefurbishedDinosaurs.LiftChecker.Tests;

using System.Text.Json;

using Xunit;

/// <summary>The synthetic program recorded and checked once, in the bundled Spice86.</summary>
public sealed class RecordedProgram : IDisposable {
    internal SyntheticProgram Program { get; } = new();

    internal (int Exit, string Output, string Error) Record { get; }
    internal (int Exit, string Output, string Error) Check { get; }

    public RecordedProgram() {
        Record = Program.Run("record");
        Check = Program.Run("check");
    }

    public void Dispose() => Program.Dispose();
}

public sealed class EndToEndTests(RecordedProgram recorded) : IClassFixture<RecordedProgram> {
    private readonly SyntheticProgram _program = recorded.Program;

    [Fact]
    public void RecordSavesACaseForEachCallAndTheGeneratedCodeWithItsGenerator() {
        Assert.Equal(0, recorded.Record.Exit);
        string cases = Path.Join(_program.GameDir, "lift", "cases", "PROG.EXE", "1000_0014");
        Assert.Equal(["0", "1"], Directory.GetDirectories(cases).Select(Path.GetFileName).Order());
        GeneratedProvenance provenance = Revisions.ReadGenerated(_program.Generated);
        Assert.Equal(Revisions.Spice86, provenance.Generator);
        Assert.Equal(Revisions.Checker, provenance.Recorder);
    }

    [Fact]
    public void CheckFindsBothCasesAgreeAndBothBranchOutcomesReached() {
        Assert.Equal(0, recorded.Check.Exit);
        Dictionary<string, string> function = Assert.Single(SyntheticProgram.ReadTsv(Path.Join(_program.Reports, "functions.tsv")),
            row => row["start"] == SyntheticProgram.FunctionStart);
        Assert.Equal("2", function["cases"]);
        Assert.Equal("2", function["agree"]);
        Assert.Equal("0", function["disagree"]);
        Assert.Equal("0", function["original failures"]);
        Assert.Equal("2", function["branch outcomes"]);
        Assert.Equal("2", function["reached"]);
        Assert.All(SyntheticProgram.ReadTsv(Path.Join(_program.Reports, "cases.tsv")), row => {
            Assert.Equal("agree", row["result"]);
            Assert.Equal("as recorded", row["replay"]);
        });
        using JsonDocument summary = JsonDocument.Parse(File.ReadAllText(Path.Join(_program.Reports, "summary.json")));
        Assert.Equal(Revisions.Spice86, summary.RootElement.GetProperty("generator").GetString());
        Assert.Equal(Revisions.Checker, summary.RootElement.GetProperty("checker").GetString());
        Assert.Equal(Revisions.Spice86, summary.RootElement.GetProperty("harness").GetString());
        Assert.Equal(1, summary.RootElement.GetProperty("agreeAndFullyCovered").GetInt32());
    }

    [Fact]
    public void InventoryWritesTheStatesAndTheRevisionsAndNeverVerifiedWhileGapsStand() {
        using SyntheticProgram copy = _program.CopyTo();
        (int exit, string output, _) = copy.Run("inventory");
        Assert.Equal(0, exit);
        Assert.Contains("no function is written as verified", output);
        Dictionary<string, Dictionary<string, string>> rows = SyntheticProgram.ReadTsv(copy.InventoryPath).ToDictionary(row => row["name"]);
        // Every case agrees and every branch outcome was reached, but the comparison has gaps.
        Assert.Equal("lifted", rows["double_it"]["lift"]);
        Assert.Equal("none", rows["never_generated"]["lift"]);
        Assert.Equal("excluded", rows["left_out"]["lift"]);
        Assert.Equal("kept by hand", rows["left_out"]["lift_reason"]);
        string[] provenance = File.ReadAllLines(copy.ProvenancePath);
        Assert.Contains("xxh3\t0", provenance);
        Assert.Contains($"lift_generator\t{Revisions.Spice86}", provenance);
        Assert.Contains($"lift_checker\t{Revisions.Checker}", provenance);
        Assert.Contains($"lift_harness\t{Revisions.Spice86}", provenance);
    }

    [Fact]
    public void CheckFindsAGeneratedMethodThatComputesSomethingElse() {
        using SyntheticProgram copy = _program.CopyTo();
        string file = Directory.GetFiles(copy.Generated, "*.cs").Single(path => File.ReadAllText(path).Contains("AX = Alu16.Inc(AX);"));
        File.WriteAllText(file, File.ReadAllText(file).Replace("AX = Alu16.Inc(AX);", "AX = Alu16.Inc(Alu16.Inc(AX));"));
        (int exit, _, _) = copy.Run("check");
        Assert.Equal(0, exit);
        Dictionary<string, string> function = SyntheticProgram.ReadTsv(Path.Join(copy.Reports, "functions.tsv"))
            .Single(row => row["start"] == SyntheticProgram.FunctionStart);
        // The first call (AX 3, doubled to 6) increments; the second (AX 7) stores and agrees.
        Assert.Equal("1", function["agree"]);
        Assert.Equal("1", function["disagree"]);
        Assert.Contains("EAX 7/8", function["first difference"]);
    }

    [Fact]
    public void CheckWithOneFunctionWritesPartialReportsAndTraces() {
        using SyntheticProgram copy = _program.CopyTo();
        (int exit, _, _) = copy.Run("check", "--function", SyntheticProgram.FunctionStart);
        Assert.Equal(0, exit);
        Assert.True(File.Exists(Path.Join(copy.Reports, "functions.partial.tsv")));
        Assert.True(File.Exists(Path.Join(copy.Reports, "summary.partial.json")));
        Assert.True(File.Exists(Path.Join(copy.Reports, "trace", "1000_0014", "0.original.txt")));
        Assert.True(File.Exists(Path.Join(copy.Reports, "trace", "1000_0014", "0.lifted.txt")));
    }

    [Fact]
    public void CheckRefusesGeneratedCodeWithoutItsGenerator() {
        using SyntheticProgram copy = _program.CopyTo();
        File.Delete(Path.Join(copy.Generated, Revisions.GeneratedProvenanceFile));
        (int exit, _, string error) = copy.Run("check");
        Assert.Equal(1, exit);
        Assert.Contains(Revisions.GeneratedProvenanceFile, error);
        Assert.False(File.Exists(Path.Join(copy.Reports, "functions.partial.tsv")));
    }

    [Fact]
    public void CheckRefusesGeneratedCodeThatIsNotACheckBuild() {
        using SyntheticProgram copy = _program.CopyTo();
        foreach (string file in Directory.GetFiles(copy.Generated, "*.cs")) {
            File.WriteAllLines(file, File.ReadAllLines(file).Where(line => !line.Contains("ServiceCalled(", StringComparison.Ordinal)));
        }
        (int exit, _, string error) = copy.Run("check");
        Assert.Equal(1, exit);
        Assert.Contains("not a check build", error);
    }

    [Fact]
    public void InventoryRefusesASummaryWithoutTheRevisions() {
        using SyntheticProgram copy = _program.CopyTo();
        string summary = Path.Join(copy.Reports, "summary.json");
        File.WriteAllText(summary, """{ "functions": 3 }""");
        string inventory = File.ReadAllText(copy.InventoryPath);
        (int exit, _, string error) = copy.Run("inventory");
        Assert.Equal(1, exit);
        Assert.Contains("has no generator", error);
        Assert.Equal(inventory, File.ReadAllText(copy.InventoryPath));
    }

    [Fact]
    public void RecordRefusesAProgramWhoseHashIsNotTheConfigs() {
        using SyntheticProgram copy = _program.CopyTo();
        copy.WriteConfig(new string('0', 64));
        Directory.Delete(copy.Work, recursive: true);
        (int exit, _, string error) = copy.Run("record");
        Assert.Equal(1, exit);
        Assert.Contains("SHA-256", error);
        // The cases of the earlier record are still there.
        Assert.True(Directory.Exists(Path.Join(copy.GameDir, "lift", "cases", "PROG.EXE", "1000_0014", "0")));
    }
}
