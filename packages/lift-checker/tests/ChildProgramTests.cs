namespace RefurbishedDinosaurs.LiftChecker.Tests;

using Xunit;

/// <summary>Runs with the end-to-end tests in one collection: the checker keeps the case it runs in a static field.</summary>
[Collection("Spice86")]
public sealed class ChildProgramTests {
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void AProgramAnotherOneStartsIsRecordedAndCheckedWithoutTheOtherProgramsCode(bool sameFirstInstruction) {
        using ChildProgram game = new(sameFirstInstruction: sameFirstInstruction);
        (int record, _, string recordError) = game.Run("record");
        Assert.Equal((0, ""), (record, recordError));
        GeneratedProvenance provenance = Revisions.ReadGenerated(game.Fixture.Generated);
        Assert.NotNull(provenance.LoadSegment);
        Assert.Equal(["1000:0000", SyntheticProgram.FunctionStart, SyntheticProgram.CallerStart], provenance.EnteredFunctions!.Keys);
        // OTHER.EXE's function at this address ran while PROG.EXE was not in memory.
        Assert.False(Directory.Exists(Path.Join(game.Fixture.GameDir, "lift", "cases", "PROG.EXE", "1000_0026")));
        // PROG.EXE exits inside its main function, and the call does not stay open for the next program.
        Assert.False(Directory.Exists(Path.Join(game.Fixture.GameDir, "lift", "cases", "PROG.EXE", "1000_0000")));

        (int check, _, string checkError) = game.Run("check");
        Assert.Equal((0, ""), (check, checkError));
        Dictionary<string, Dictionary<string, string>> functions =
            SyntheticProgram.ReadTsv(Path.Join(game.Fixture.Reports, "functions.tsv")).ToDictionary(row => row["start"]);
        foreach (string start in new[] { SyntheticProgram.FunctionStart, SyntheticProgram.CallerStart }) {
            Assert.Equal((start, ""), (start, functions[start]["first difference"]));
            Assert.NotEqual("0", functions[start]["cases"]);
            Assert.Equal(functions[start]["cases"], functions[start]["agree"]);
        }
        Assert.Equal("2", functions[SyntheticProgram.FunctionStart]["reached"]);
        // OTHER.EXE has a function at the same linear address under the next segment.
        Assert.Contains($"_{provenance.LoadSegment}_0014_", functions[SyntheticProgram.FunctionStart]["method"]);
        Assert.Equal("", functions["1000:0026"]["method"]);
        // PROG.EXE runs on into this one, and only OTHER.EXE calls code at its address.
        Assert.Equal("", functions["1000:0017"]["method"]);
        Assert.All(SyntheticProgram.ReadTsv(Path.Join(game.Fixture.Reports, "cases.tsv")), row => Assert.Equal("as recorded", row["replay"]));

        Assert.Equal(0, game.Fixture.Run("inventory").Exit);
        Dictionary<string, Dictionary<string, string>> rows = SyntheticProgram.ReadTsv(game.Fixture.InventoryPath).ToDictionary(row => row["name"]);
        Assert.Equal("lifted", rows["double_it"]["lift"]);
        Assert.Equal("none", rows["never_generated"]["lift"]);
        Assert.Equal("none", rows["ran_into"]["lift"]);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void AnotherProgramsFunctionWhereACallReturnsIsNoJump(bool sameSegment) {
        using ChildProgram game = new(other: ChildProgram.OtherWithAFunctionAfterACall(sameSegment));
        (int record, _, string recordError) = game.Run("record");
        Assert.Equal((0, ""), (record, recordError));
        (int check, _, string checkError) = game.Run("check");
        Assert.Equal((0, ""), (check, checkError));
        Dictionary<string, string> caller = SyntheticProgram.ReadTsv(Path.Join(game.Fixture.Reports, "functions.tsv"))
            .Single(row => row["start"] == SyntheticProgram.CallerStart);
        Assert.Equal("", caller["first difference"]);
        Assert.Equal(("2", "2"), (caller["cases"], caller["agree"]));
    }

    [Fact]
    public void AProgramThatGetsTheSameMemoryBlockIsNotTakenForTheCheckedOne() {
        using ChildProgram game = new();
        File.WriteAllText(Path.Join(game.Fixture.Installed, "START.BAT"), "C:\\PROG.EXE\r\nC:\\HIGH.EXE\r\n");
        game.WriteConfig(cdDrive: null, startProgram: "START.BAT");
        (int exit, _, string error) = game.Fixture.Run("record");
        Assert.Equal((0, ""), (exit, error));
        string[] entered = [.. Revisions.ReadGenerated(game.Fixture.Generated).EnteredFunctions!.Keys];
        Assert.Contains(SyntheticProgram.FunctionStart, entered);
        Assert.DoesNotContain("1000:0026", entered);
    }

    [Fact]
    public void AProgramThatRunsAnotherOneOverItselfIsRecordedAgainAfterwards() {
        using ChildProgram game = new();
        File.AppendAllText(game.Fixture.InventoryPath, "1000:0800\t2\tbefore_and_after\t\t\tnone\t\n1000:0900\t2\tafter\t\t\tnone\t\n");
        game.WriteConfig(cdDrive: null, checkedProgram: "SWAP.EXE", startProgram: "SWAP.EXE");
        (int record, _, string recordError) = game.Fixture.Run("record");
        Assert.Equal((0, ""), (record, recordError));
        (int check, _, string checkError) = game.Fixture.Run("check");
        Assert.Equal((0, ""), (check, checkError));
        Dictionary<string, Dictionary<string, string>> functions =
            SyntheticProgram.ReadTsv(Path.Join(game.Fixture.Reports, "functions.tsv")).ToDictionary(row => row["start"]);
        Assert.Equal(("2", "2"), (functions["1000:0800"]["cases"], functions["1000:0800"]["agree"]));
        Assert.Equal(("1", "1"), (functions["1000:0900"]["cases"], functions["1000:0900"]["agree"]));
    }

    [Fact]
    public void ABatchFileCannotStartTheRunWithACd() {
        using ChildProgram game = new();
        File.WriteAllText(Path.Join(game.Fixture.Installed, "START.BAT"), "C:\\MENU.EXE\r\n");
        game.WriteConfig(startProgram: "START.BAT");
        (int exit, _, string error) = game.Run("record");
        Assert.Equal(1, exit);
        Assert.Contains("startProgram is a batch file", error);
    }

    [Fact]
    public void RecordFailsWhenTheCheckedProgramIsNeverStarted() {
        using ChildProgram game = new(startsProgram: false);
        (int exit, _, string error) = game.Run("record");
        Assert.Equal(1, exit);
        Assert.Contains("never started PROG.EXE", error);
        Assert.Contains("OTHER.EXE", error);
        Assert.False(Directory.Exists(game.Fixture.Generated));
    }

    [Fact]
    public void TheProgramFindsNoCdWithoutOne() {
        // MENU.EXE asks for the drive first, so the run above proves the mount: without it, nothing starts.
        using ChildProgram game = new();
        game.WriteConfig(cdDrive: null);
        (int exit, _, string error) = game.Fixture.Run("record");
        Assert.Equal(1, exit);
        Assert.Contains("never started PROG.EXE", error);
    }

    [Fact]
    public void EachCopyStartsWithTheRecordedCdMediaChangeFlag() {
        using ChildProgram game = new();
        game.UseCdMediaChangeProgram();
        (int record, _, string recordError) = game.Run("record");
        Assert.Equal((0, ""), (record, recordError));
        string caseRoot = Path.Join(game.Fixture.GameDir, "lift", "cases", "PROG.EXE", "1000_0010");
        string directory = Assert.Single(Directory.GetDirectories(caseRoot));
        CaseData data = CaseData.Load(directory);
        Assert.True(Assert.Single(data.Devices!.CdRom!.Drives).Drive.MediaChanged);
        Assert.Equal(0xFFu, data.Exit.Eax & 0xFF);

        (int check, _, string checkError) = game.Run("check", "--function", "1000:0010");
        Assert.Equal((0, ""), (check, checkError));
        string report = Path.Join(game.Fixture.Reports, "cases.partial.tsv");
        Dictionary<string, string> result = Assert.Single(SyntheticProgram.ReadTsv(report));
        Assert.Equal(("agree", "as recorded"), (result["result"], result["replay"]));

        game.WriteConfig(cdDrive: "E", startProgram: "PROG.EXE");
        (int wrongDrive, _, string wrongDriveError) = game.Run("check", "--function", "1000:0010");
        Assert.Equal(1, wrongDrive);
        Assert.Equal($"{directory} was recorded with CD-ROM drive D: mount the recorded image at that drive", wrongDriveError.TrimEnd());

        data.Devices = data.Devices with { CdRom = null };
        data.Save(directory, CaseData.LoadRam(directory));
        game.WriteConfig(startProgram: "PROG.EXE");
        (int oldCase, _, string oldCaseError) = game.Run("check", "--function", "1000:0010");
        Assert.Equal((0, ""), (oldCase, oldCaseError));
        result = Assert.Single(SyntheticProgram.ReadTsv(report));
        Assert.Equal("original failed", result["result"]);
        Assert.Contains("case has no CD-ROM snapshot", result["first difference"]);
        Assert.Equal(("0", "0"), (result["original events"], result["lifted events"]));
    }

    [Fact]
    public void ACdImageAndTheConfigsDriveNeedEachOther() {
        using ChildProgram game = new();
        Directory.CreateDirectory(game.Fixture.Generated);
        (int withoutImage, _, string imageError) = game.Fixture.Run("record");
        Assert.Equal(1, withoutImage);
        Assert.Contains("give --cd", imageError);
        (int missing, _, string missingError) = game.Fixture.Run("record", "--cd", Path.Join(game.Fixture.Root, "none.iso"));
        Assert.Equal(1, missing);
        Assert.Contains("does not exist", missingError);
        game.WriteConfig(cdDrive: null);
        (int withoutDrive, _, string driveError) = game.Run("record");
        Assert.Equal(1, withoutDrive);
        Assert.Contains("--cd needs a cdDrive", driveError);
        // Refused before the last record was deleted.
        Assert.True(Directory.Exists(game.Fixture.Generated));
    }

    [Theory]
    [InlineData("C")]
    [InlineData("Z")]
    [InlineData("DE")]
    [InlineData("1")]
    public void ACdDriveThatIsNoFreeLetterIsRefused(string drive) {
        using ChildProgram game = new();
        game.WriteConfig(cdDrive: drive);
        (int exit, _, string error) = game.Run("record");
        Assert.Equal(1, exit);
        Assert.Contains("not a letter from D to Y", error);
    }

    [Fact]
    public void ACheckedProgramThatIsNoExeIsRefused() {
        using ChildProgram game = new();
        Directory.CreateDirectory(game.Fixture.Generated);
        File.WriteAllBytes(Path.Join(game.Fixture.Installed, "PROG.COM"), [0xCD, 0x20]);
        game.WriteConfig(checkedProgram: "PROG.COM");
        (int exit, _, string error) = game.Run("record");
        Assert.Equal(1, exit);
        Assert.Contains("PROG.COM is not an MZ executable", error);
        // Refused before the last record was deleted.
        Assert.True(Directory.Exists(game.Fixture.Generated));
    }

    [Fact]
    public void TheStartProgramNeedsItsOwnHash() {
        using ChildProgram game = new();
        game.WriteConfig(withStartSha256: false);
        Assert.Contains("need each other", game.Run("record").Error);
        game.WriteConfig(startSha256: new string('0', 64));
        (int exit, _, string error) = game.Run("record");
        Assert.Equal(1, exit);
        Assert.Contains("MENU.EXE has SHA-256", error);
    }
}
