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

[Collection("Spice86")]
public sealed class EndToEndTests(RecordedProgram recorded) : IClassFixture<RecordedProgram> {
    private readonly SyntheticProgram _program = recorded.Program;

    [Fact]
    public void RecordSavesACaseForEachCallAndTheGeneratedCodeWithItsGenerator() {
        Assert.Equal(0, recorded.Record.Exit);
        string cases = Path.Join(_program.GameDir, "lift", "cases", "PROG.EXE", "1000_0014");
        Assert.Equal(["0", "1", "2"], Directory.GetDirectories(cases).Select(Path.GetFileName).Order());
        GeneratedProvenance provenance = Revisions.ReadGenerated(_program.Generated);
        Assert.Equal(Revisions.Spice86, provenance.Generator);
        Assert.Equal(Revisions.Checker, provenance.Recorder);
    }

    [Fact]
    public void CheckFindsEveryCaseAgreesAndBothBranchOutcomesReached() {
        Assert.Equal(0, recorded.Check.Exit);
        Dictionary<string, string> function = Assert.Single(SyntheticProgram.ReadTsv(Path.Join(_program.Reports, "functions.tsv")),
            row => row["start"] == SyntheticProgram.FunctionStart);
        Assert.Equal("3", function["cases"]);
        Assert.Equal("3", function["agree"]);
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
        Assert.Equal(2, summary.RootElement.GetProperty("agreeAndFullyCovered").GetInt32());
    }

    [Fact]
    public void CheckFollowsAnInterruptACallAndAJumpInBothCopies() {
        using SyntheticProgram copy = _program.CopyTo();
        (int exit, _, _) = copy.Run("check", "--function", SyntheticProgram.CallerStart);
        Assert.Equal(0, exit);
        Dictionary<string, string> function = Assert.Single(SyntheticProgram.ReadTsv(Path.Join(copy.Reports, "functions.partial.tsv")));
        Assert.Equal("1", function["cases"]);
        Assert.Equal("1", function["agree"]);
        foreach (string trace in new[] { "0.original.txt", "0.lifted.txt" }) {
            string[] events = File.ReadAllLines(Path.Join(copy.Reports, "trace", "1000_002A", trace))
                .Where(line => !line.StartsWith("W ", StringComparison.Ordinal))
                .Select(line => line.Split(' ')[0])
                .ToArray();
            Assert.Equal(["SVC", "CALL", "JMP", "exit"], events);
        }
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
        // The calls with AX 3 and 4 increment; the one with AX 7 stores and agrees.
        Assert.Equal("1", function["agree"]);
        Assert.Equal("2", function["disagree"]);
        Assert.Contains("EAX 7/8", function["first difference"]);
    }

    [Fact]
    public void CheckRunsAMethodThatTakesItsEntryOffset() {
        // The shape the generator prints for a method with several entries; 0 is the first entry.
        using SyntheticProgram copy = _program.CopyTo();
        foreach (string file in Directory.GetFiles(copy.Generated, "*.cs")) {
            string source = File.ReadAllText(file);
            string method = System.Text.RegularExpressions.Regex.Match(source, @"\w+_0014_[0-9A-F]{5}\(\)").Value;
            if (method.Length > 0) {
                File.WriteAllText(file, source
                    .Replace($"Action {method} {{", $"Action {method[..^2]}(int loadOffset) {{", StringComparison.Ordinal)
                    .Replace(method, $"{method[..^2]}(0x0000)", StringComparison.Ordinal));
            }
        }
        (int exit, _, string error) = copy.Run("check");
        Assert.Equal("", error);
        Assert.Equal(0, exit);
        Dictionary<string, Dictionary<string, string>> functions = SyntheticProgram.ReadTsv(Path.Join(copy.Reports, "functions.tsv")).ToDictionary(row => row["start"]);
        Assert.Equal("3", functions[SyntheticProgram.FunctionStart]["agree"]);
        Assert.Equal("1", functions[SyntheticProgram.CallerStart]["agree"]);
    }

    [Fact]
    public void CheckFollowsCodeThatRunsOnIntoAFunctionAndCodePatchedBetweenCases() {
        using SyntheticProgram program = new(SyntheticProgram.TransfersCode, SyntheticProgram.TransfersRows);
        Assert.Equal(0, program.Run("record").Exit);
        (int exit, _, string error) = program.Run("check");
        Assert.Equal("", error);
        Assert.Equal(0, exit);
        Assert.All(SyntheticProgram.ReadTsv(Path.Join(program.Reports, "cases.tsv")), row => {
            Assert.Equal((row["function"], row["case"], "", "agree"), (row["function"], row["case"], row["first difference"], row["result"]));
            Assert.Equal("as recorded", row["replay"]);
        });
        Dictionary<string, string> cases = SyntheticProgram.ReadTsv(Path.Join(program.Reports, "functions.tsv")).ToDictionary(row => row["start"], row => row["cases"]);
        Assert.Equal(["1", "2", "2", "2"], [cases["1000:0024"], cases["1000:0027"], cases["1000:0030"], cases["1000:0034"]]);
    }

    [Fact]
    public void CheckFollowsTheTransfersTheGeneratorPrintsInTheirOwnForm() {
        using SyntheticProgram program = new(SyntheticProgram.DetoursCode, SyntheticProgram.DetoursRows);
        Assert.Equal(0, program.Run("record").Exit);
        (int exit, _, string error) = program.Run("check");
        Assert.Equal("", error);
        Assert.Equal(0, exit);
        List<Dictionary<string, string>> functions = SyntheticProgram.ReadTsv(Path.Join(program.Reports, "functions.tsv"));
        Assert.All(functions, function => {
            Assert.Equal((function["start"], ""), (function["start"], function["first difference"]));
            Assert.NotEqual("0", function["cases"]);
            Assert.Equal(function["cases"], function["agree"]);
        });
    }

    [Fact]
    public void EachCopyStartsWithTheExpandedMemoryOfTheRecordedCall() {
        using SyntheticProgram program = new(SyntheticProgram.ExpandedMemoryCode, SyntheticProgram.ExpandedMemoryRows);
        Assert.Equal(0, program.Run("record").Exit);
        Assert.Equal(0, program.Run("check").Exit);
        List<Dictionary<string, string>> cases = SyntheticProgram.ReadTsv(Path.Join(program.Reports, "cases.tsv"));
        Assert.Equal(["1000:0040", "1000:0040", "1000:0060"], cases.Select(row => row["function"]));
        Assert.All(cases, row => Assert.Equal(("agree", "", "as recorded"), (row["result"], row["first difference"], row["replay"])));
    }

    [Fact]
    public void CheckComparesAPageThatTheCopyUnmappedAfterMoreWritesThanItKeeps() {
        using SyntheticProgram program = new(SyntheticProgram.ExpandedMemoryFillCode, SyntheticProgram.ExpandedMemoryFillRows);
        Assert.Equal(0, program.Run("record").Exit);
        Assert.Equal(0, program.Run("check").Exit);
        Dictionary<string, string> right = Assert.Single(SyntheticProgram.ReadTsv(Path.Join(program.Reports, "cases.tsv")));
        Assert.Equal(("agree", ""), (right["result"], right["first difference"]));
        Assert.True(int.Parse(right["original events"], System.Globalization.CultureInfo.InvariantCulture) > CopyResult.KeptEvents);
        string file = Directory.GetFiles(program.Generated, "*.cs").Single(path => File.ReadAllText(path).Contains("AL = 0x5A;"));
        File.WriteAllText(file, File.ReadAllText(file).Replace("AL = 0x5A;", "AL = 0x5B;"));
        Assert.Equal(0, program.Run("check").Exit);
        Dictionary<string, string> wrong = Assert.Single(SyntheticProgram.ReadTsv(Path.Join(program.Reports, "cases.tsv")));
        Assert.Equal(("disagree", "page 1 of EMS handle 1 differs at the end at 0000: 5A/5B"), (wrong["result"], wrong["first difference"]));
    }

    [Fact]
    public void CheckRefusesACaseWithTheEmsDriverWhenTheConfigTurnsItOff() {
        using SyntheticProgram copy = _program.CopyTo();
        // Spice86 leaves the driver out only when both are off.
        copy.WriteConfig(Convert.ToHexStringLower(System.Security.Cryptography.SHA256.HashData(copy.Executable)), spice86Arguments: ["--Ems", "false", "--Xms", "false"]);
        (int exit, _, string error) = copy.Run("check", "--function", SyntheticProgram.FunctionStart);
        Assert.Equal(1, exit);
        Assert.Contains("was recorded with the EMS driver", error);
        Assert.False(File.Exists(Path.Join(copy.Reports, "functions.partial.tsv")));
    }

    [Fact]
    public void CheckRefusesAFunctionTheInventoryDoesNotHave() {
        using SyntheticProgram copy = _program.CopyTo();
        (int exit, _, string error) = copy.Run("check", "--function", "1000:0015");
        Assert.Equal(1, exit);
        Assert.Contains("1000:0015 is not the start of a function", error);
        Assert.False(File.Exists(Path.Join(copy.Reports, "functions.partial.tsv")));
    }

    [Fact]
    public void InventoryRefusesARowTheLastCheckDidNotSee() {
        using SyntheticProgram copy = _program.CopyTo();
        File.AppendAllText(copy.InventoryPath, "1000:0040\t2\tadded_later\t\t\tnone\t\n");
        string inventory = File.ReadAllText(copy.InventoryPath);
        (int exit, _, string error) = copy.Run("inventory");
        Assert.Equal(1, exit);
        Assert.Contains("has no row for 1000:0040", error);
        Assert.Equal(inventory, File.ReadAllText(copy.InventoryPath));
    }

    [Fact]
    public void AnInventoryAddressThatIsNotHexFailsTheCommand() {
        using SyntheticProgram program = new(SyntheticProgram.Code, "1000:00G4\t18\tdouble_it\t\t\tnone\t\n");
        (int exit, _, string error) = program.Run("record");
        Assert.Equal(1, exit);
        Assert.NotEqual("", error);
    }

    [Fact]
    public void CheckAndInventoryRefuseTheFilesOfAnotherBuild() {
        using SyntheticProgram copy = _program.CopyTo();
        copy.WriteConfig(Convert.ToHexStringLower(System.Security.Cryptography.SHA256.HashData(copy.Executable)), build: "BLD-OTHER-1.0");
        CopyBuild(copy, "BLD-TEST-1.0", "BLD-OTHER-1.0");
        (int check, _, string checkError) = copy.Run("check");
        Assert.Equal(1, check);
        Assert.Contains("is about BLD-TEST-1.0", checkError);
        (int inventory, _, string inventoryError) = copy.Run("inventory");
        Assert.Equal(1, inventory);
        Assert.Contains("is about BLD-TEST-1.0", inventoryError);
    }

    private static void CopyBuild(SyntheticProgram program, string from, string to) {
        string target = Path.Join(program.Repository, "coverage", to);
        Directory.CreateDirectory(target);
        foreach (string file in Directory.GetFiles(Path.Join(program.Repository, "coverage", from))) {
            File.Copy(file, Path.Join(target, Path.GetFileName(file)));
        }
    }

    [Fact]
    public void RecordRefusesAnInputStepItCannotPlayBeforeItDeletesTheLastRecord() {
        using SyntheticProgram copy = _program.CopyTo();
        copy.WriteConfig(Convert.ToHexStringLower(System.Security.Cryptography.SHA256.HashData(copy.Executable)), input: [new { cycle = 1000, key = "Entr", pressed = true }]);
        (int exit, _, string error) = copy.Run("record");
        Assert.Equal(1, exit);
        Assert.Contains("the input step at cycle 1000 has the key 'Entr'", error);
        Assert.True(Directory.Exists(Path.Join(copy.GameDir, "lift", "cases", "PROG.EXE", "1000_0014", "0")));
    }

    [Fact]
    public void RecordCopiesTheDriveAgainAfterAnInstallationWithAnotherProgram() {
        using SyntheticProgram copy = _program.CopyTo();
        Directory.Delete(copy.Work, recursive: true);
        string program = Path.Join(copy.Installed, "PROG.EXE");
        File.WriteAllBytes(program, [.. copy.Executable, 0]);
        Assert.Equal(1, copy.Run("record").Exit);
        File.WriteAllBytes(program, copy.Executable);
        Assert.Equal(0, copy.Run("record").Exit);
    }

    [Fact]
    public void RecordStartsFromANewCopyOfTheDrive() {
        using SyntheticProgram copy = _program.CopyTo();
        string left = Path.Join(copy.Work, "c", "SAVED.DAT");
        File.WriteAllText(left, "written by the last run");
        Assert.Equal(0, copy.Run("record").Exit);
        Assert.False(File.Exists(left));
    }

    [Fact]
    public void RecordFailsWhenTheDumpHasNoGeneratedProject() {
        using SyntheticProgram copy = _program.CopyTo();
        string dump = Path.Join(copy.Root, "empty-dump");
        Directory.CreateDirectory(dump);
        Recorder recorder = new(LiftConfig.Load(copy.ConfigPath), LiftPaths.Create(copy.Repository, copy.GameDir), null);
        Assert.Contains("no generated project", Assert.Throws<InvalidDataException>(() => recorder.CopyGeneratedProject(dump)).Message);
    }

    [Fact]
    public void AFileThatCannotBeOpenedAgainLeavesTheOthersPutBack() {
        using SyntheticProgram copy = _program.CopyTo();
        using EmulatorSession session = EmulatorSession.Create(LiftConfig.Load(copy.ConfigPath),
            Path.Join(copy.Work, "check-c"), Path.Join(copy.Work, "files-dump"));
        Spice86.Core.Emulator.OperatingSystem.DosFileManager manager = session.Machine.Dos.FileManager;
        string name = @"C:\GAME\PROG.EXE";
        string? problem = DosFiles.Apply(manager, [new OpenFile(6, @"C:\MISSING.DAT", false, 0), new OpenFile(7, name, false, 9)]);
        Assert.Equal("handle 6 could not be opened again", problem);
        Assert.Equal(9, manager.OpenFiles[7]!.Position);
    }

    [Fact]
    public void CheckReplacesADriveWithAReadOnlyFile() {
        using SyntheticProgram copy = _program.CopyTo();
        string file = Path.Join(copy.Work, "check-c", "SAVED.DAT");
        File.WriteAllText(file, "written by the program");
        File.SetAttributes(file, FileAttributes.ReadOnly);
        (int exit, _, string error) = copy.Run("check", "--function", SyntheticProgram.FunctionStart);
        Assert.Equal("", error);
        Assert.Equal(0, exit);
        Assert.False(File.Exists(file));
    }

    [Fact]
    public void RecordFailsWhenSpice86CannotStartTheProgram() {
        using SyntheticProgram copy = _program.CopyTo();
        // More memory than DOS has.
        byte[] image = [.. copy.Executable];
        image[0x0A] = 0x00;
        image[0x0B] = 0xF0;
        File.WriteAllBytes(Path.Join(copy.Installed, "PROG.EXE"), image);
        copy.WriteConfig(Convert.ToHexStringLower(System.Security.Cryptography.SHA256.HashData(image)));
        Directory.Delete(copy.Work, recursive: true);
        (int exit, _, string error) = copy.Run("record");
        Assert.Equal(1, exit);
        Assert.Contains("could not start", error);
    }

    [Fact]
    public void InventoryLeavesTheStatesAloneWhenTheProvenanceFileIsMissing() {
        using SyntheticProgram copy = _program.CopyTo();
        File.Delete(copy.ProvenancePath);
        string inventory = File.ReadAllText(copy.InventoryPath);
        Assert.Equal(1, copy.Run("inventory").Exit);
        Assert.Equal(inventory, File.ReadAllText(copy.InventoryPath));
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
    public void CheckRefusesGeneratedCodeBelowTheExactLevel() {
        using SyntheticProgram copy = _program.CopyTo();
        foreach (string file in Directory.GetFiles(copy.Generated, "*.cs")) {
            File.WriteAllText(file, File.ReadAllText(file).Replace(". Fidelity: Exact", "", StringComparison.Ordinal));
        }
        (int exit, _, string error) = copy.Run("check");
        Assert.Equal(1, exit);
        Assert.Contains("Fidelity: Exact", error);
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
    public void InventoryCombinesTheRecordingsItIsGivenAndNamesTheOnesItIsNot() {
        using SyntheticProgram copy = _program.CopyTo();
        string sha256 = Hash(copy);
        copy.WriteConfig(sha256, recording: "one-case", casesPerFunction: 1);
        Assert.Equal(0, copy.Run("record").Exit);
        Assert.Equal(0, copy.Run("check").Exit);
        // The recording without a name keeps its cases, its code and its reports.
        Assert.Equal(["0", "1", "2"], Cases(copy, "PROG.EXE"));
        Assert.Equal(["0"], Cases(copy, "PROG.EXE@one-case"));
        Assert.True(File.Exists(Path.Join(copy.Generated + "@one-case", Revisions.GeneratedProvenanceFile)));
        string unnamed = Path.Join(copy.Root, "unnamed.json");
        copy.WriteConfig(sha256, path: unnamed);

        (int exit, string output, string error) = copy.Run("inventory", "--config", unnamed);
        Assert.Equal("", error);
        Assert.Equal(0, exit);
        Assert.Contains("recordings one-case, (unnamed): functions with cases 2, all cases agree 2, some case disagrees 0, original failed 0, every branch outcome reached by some recording 2", output);
        Assert.DoesNotContain("not combined", output);
        Dictionary<string, string> combined = SyntheticProgram.ReadTsv(Path.Join(copy.GameDir, "lift", "reports", "PROG.EXE.combined.tsv"))
            .Single(row => row["start"] == SyntheticProgram.FunctionStart);
        Assert.Equal(("one-case:1 (unnamed):3", "4", "4"), (combined["recordings"], combined["cases"], combined["agree"]));
        Assert.Equal(("2", "2", ""), (combined["branch outcomes"], combined["reached"], combined["unreached"]));
        Assert.Equal(("", ""), (combined["indirect jumps"], combined["decode problem"]));
        Assert.Contains("lift_recordings\tone-case (unnamed)", File.ReadAllLines(copy.ProvenancePath));

        (exit, output, _) = copy.Run("inventory");
        Assert.Equal(0, exit);
        Assert.Contains("not combined, because no --config names them: (unnamed)" + Environment.NewLine, output);
        Assert.Contains("lift_recordings\tone-case", File.ReadAllLines(copy.ProvenancePath));

        // One recorded and not checked is named as well, and one of another build with the same inventory file is not.
        Directory.Delete(copy.Reports, recursive: true);
        string otherBuild = copy.Reports + "@other-build";
        SyntheticProgram.CopyDirectory(copy.Reports + "@one-case", otherBuild);
        string summary = Path.Join(otherBuild, "summary.json");
        File.WriteAllText(summary, File.ReadAllText(summary).Replace("BLD-TEST-1.0", "BLD-TEST-2.0", StringComparison.Ordinal));
        (exit, output, _) = copy.Run("inventory");
        Assert.Equal(0, exit);
        Assert.Contains("not combined, because no --config names them: (unnamed) (not checked since its record)" + Environment.NewLine, output);
    }

    [Fact]
    public void InventoryRefusesARecordingMadeAgainAfterItsLastCheck() {
        using SyntheticProgram copy = _program.CopyTo();
        string inventory = File.ReadAllText(copy.InventoryPath);
        Assert.Equal(0, copy.Run("record").Exit);
        // A check of one function is not a full check.
        Assert.Equal(0, copy.Run("check", "--function", SyntheticProgram.FunctionStart).Exit);
        (int exit, _, string error) = copy.Run("inventory");
        Assert.Equal(1, exit);
        Assert.Contains("the recording (unnamed) has no full check since its last record: run check", error);
        Assert.Equal(inventory, File.ReadAllText(copy.InventoryPath));
        Assert.Equal(0, copy.Run("check").Exit);
        Assert.Equal(0, copy.Run("inventory").Exit);
    }

    [Fact]
    public void InventoryRefusesRecordingsThatDoNotBelongTogether() {
        using SyntheticProgram copy = _program.CopyTo();
        string inventory = File.ReadAllText(copy.InventoryPath);
        string other = Path.Join(copy.Root, "other.json");
        void Refuses(string message) {
            (int exit, _, string error) = copy.Run("inventory", "--config", other);
            Assert.Equal(1, exit);
            Assert.Contains(message, error);
            Assert.Equal(inventory, File.ReadAllText(copy.InventoryPath));
        }
        copy.WriteConfig(Hash(copy), path: other);
        Refuses("two configs have no recording name");
        copy.WriteConfig(new string('0', 64), recording: "other", path: other);
        Refuses("the configs are about different programs");
        copy.WriteConfig(Hash(copy), recording: "Not A Name", path: other);
        Refuses("recording is 'Not A Name'");
        // A recording that was never checked.
        copy.WriteConfig(Hash(copy), recording: "other", path: other);
        Refuses("the recording other has no full check");
        // One that another version of the checker checked.
        SyntheticProgram.CopyDirectory(copy.Reports, copy.Reports + "@other");
        string summary = Path.Join(copy.Reports + "@other", "summary.json");
        File.WriteAllText(summary, File.ReadAllText(summary).Replace(Revisions.Checker, "an older checker", StringComparison.Ordinal));
        Refuses("with different versions of the checker");
        // Reports from before the checker listed the outcomes it reached.
        string functions = Path.Join(copy.Reports + "@other", "functions.tsv");
        File.WriteAllLines(functions, File.ReadAllLines(functions).Select(line => line[..line.LastIndexOf('\t')]));
        Refuses("has no column 'reached outcomes'");
    }

    private static string Hash(SyntheticProgram program) =>
        Convert.ToHexStringLower(System.Security.Cryptography.SHA256.HashData(program.Executable));

    private static string[] Cases(SyntheticProgram program, string folder) =>
        [.. Directory.GetDirectories(Path.Join(program.GameDir, "lift", "cases", folder, "1000_0014")).Select(path => Path.GetFileName(path)!).Order()];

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
