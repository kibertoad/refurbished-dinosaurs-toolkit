namespace RefurbishedDinosaurs.LiftChecker.Tests;

using Spice86.Core.Emulator.InterruptHandlers.Dos.Ems;

using Xunit;

public sealed class ProgramTests {
    private static (int Exit, string Output, string Error) Run(params string[] args) {
        StringWriter output = new();
        StringWriter error = new();
        return (Program.Run(args, output, error), output.ToString(), error.ToString());
    }

    [Fact]
    public void VersionNamesTheCheckerAndThePinnedSpice86() {
        (int exit, string output, _) = Run("version");
        Assert.Equal(0, exit);
        Assert.Contains("checker RefurbishedDinosaurs.LiftChecker ", output);
        Assert.Matches(@"spice86 https://github\.com/OpenRakis/Spice86@[0-9a-f]{40}", output);
    }

    [Theory]
    [InlineData]
    [InlineData("replace")]
    [InlineData("check", "--config")]
    [InlineData("check", "stray")]
    [InlineData("check", "--functoin", "1000:0014")]
    [InlineData("inventory", "--work", "run")]
    [InlineData("record", "--config", "a.json", "--config", "b.json")]
    [InlineData("check", "--config", "a.json", "--config", "b.json")]
    public void AnUnknownCommandOrAMalformedOptionIsAUsageError(params string[] args) {
        (int exit, _, string error) = Run(args);
        Assert.Equal(2, exit);
        Assert.Contains("Usage:", error);
    }

    [Fact]
    public void AMissingRequiredOptionIsAUsageError() {
        using SyntheticProgram program = new();
        (int exit, _, string error) = Run("inventory", "--config", program.ConfigPath);
        Assert.Equal(2, exit);
        Assert.Contains("--game-dir is required", error);
    }

    [Fact]
    public void ARepositoryWithoutCoverageIsRefused() {
        using SyntheticProgram program = new();
        (int exit, _, string error) = Run("inventory", "--config", program.ConfigPath, "--game-dir", program.GameDir, "--repository", program.Root);
        Assert.Equal(1, exit);
        Assert.Contains("has no coverage folder", error);
    }

    [Fact]
    public void AConfigWithoutARequiredFieldIsRefused() {
        using SyntheticProgram program = new();
        File.WriteAllText(program.ConfigPath, """{ "build": "BLD-TEST-1.0" }""");
        (int exit, _, string error) = program.Run("inventory");
        Assert.Equal(1, exit);
        Assert.Contains("required", error);
    }
}

public sealed class InventoryTests {
    private static string Write(string text) {
        string path = Path.Join(Path.GetTempPath(), "lift-checker-tests", Guid.NewGuid().ToString("N") + ".tsv");
        Directory.CreateDirectory(Path.GetDirectoryName(path)!);
        File.WriteAllText(path, text);
        return path;
    }

    [Fact]
    public void ReadsRowsAndTheirBodyRanges() {
        Inventory inventory = Inventory.Load(Write(Inventory.Header + "\n1000:0010\t6\tone\t\t\tnone\t\n1000:0020\t8\ttwo\t\t1000:0020..1000:0024 1000:FFFC..1000:0000\tlifted\t\n"));
        Assert.Equal([(0x1000, 0x10, 0x16)], inventory.Rows[0].BodyRanges);
        // A range that ends at the end of its segment ends at 0x10000.
        Assert.Equal([(0x1000, 0x20, 0x24), (0x1000, 0xFFFC, 0x10000)], inventory.Rows[1].BodyRanges);
    }

    [Fact]
    public void RefusesAnotherHeaderOrAShortRow() {
        Assert.Throws<InvalidDataException>(() => Inventory.Load(Write("start\tsize\n1000:0010\t6\n")));
        Assert.Throws<InvalidDataException>(() => Inventory.Load(Write(Inventory.Header + "\n1000:0010\t6\tone\n")));
    }

    [Fact]
    public void RefusesARangeThatCrossesSegments() {
        Inventory inventory = Inventory.Load(Write(Inventory.Header + "\n1000:0010\t6\tone\t\t1000:0010..1001:0006\tnone\t\n"));
        Assert.Throws<InvalidDataException>(() => inventory.Rows[0].BodyRanges);
    }

    [Fact]
    public void MapsTheInventorysNotationToTheRunsLoadSegment() {
        AddressMap map = new(inventorySegment: 0x1000, loadSegment: 0x017E);
        Assert.Equal(((ushort)0x017E, (ushort)0x0014), map.ToRun(0x1000, 0x0014));
        Assert.Equal(((ushort)0x1000, (ushort)0x0014), map.ToInventory(0x017E, 0x0014));
        Assert.Throws<InvalidDataException>(() => AddressMap.ReadInitialCs([0x4E, 0x45]));
    }
}

public sealed class ComparisonTests {
    // The stack segment's base is 0x20000 and the function was entered with SP 0x100.
    private static readonly Registers Entry = new() { Ss = 0x2000, Esp = 0x100 };

    [Fact]
    public void WritesToDifferentAddressesMayComeInAnotherOrder() {
        Comparison comparison = new(Entry, lowestStack: 0xFC);
        comparison.CompareEvents(["W 00500=01", "W 00501=02", "OUT 0060 8 01"], ["W 00501=02", "W 00500=01", "OUT 0060 8 01"]);
        Assert.Null(comparison.Difference);
        Assert.Empty(comparison.Notes);
    }

    [Fact]
    public void TheBytesOneAddressReceivesMustMatchInOrder() {
        Comparison comparison = new(Entry, lowestStack: 0xFC);
        comparison.CompareEvents(["W 00500=01", "W 00500=02"], ["W 00500=02", "W 00500=01"]);
        Assert.Equal("before the first other event: 00500 receives 01 02 in the original and 02 01 in the lifted copy", comparison.Difference);
    }

    [Fact]
    public void AWriteMayNotMoveAcrossAnotherEvent() {
        Comparison comparison = new(Entry, lowestStack: 0xFC);
        comparison.CompareEvents(["W 00500=01", "OUT 0060 8 01"], ["OUT 0060 8 01", "W 00500=01"]);
        Assert.NotNull(comparison.Difference);
    }

    [Fact]
    public void OtherEventsCompareInOrderAndToTheEnd() {
        Comparison different = new(Entry, lowestStack: 0xFC);
        different.CompareEvents(["INT 21"], ["INT 10"]);
        Assert.Equal("event 0: original 'INT 21', lifted 'INT 10'", different.Difference);
        Comparison longer = new(Entry, lowestStack: 0xFC);
        longer.CompareEvents(["INT 21"], ["INT 21", "INT 10"]);
        Assert.Equal("event 1: the lifted copy goes on with 'INT 10'", longer.Difference);
    }

    [Fact]
    public void AFrameRegionDifferenceIsANoteAndADifferenceAtTheEntrySpIsNot() {
        Comparison frame = new(Entry, lowestStack: 0xFC);
        frame.CompareEvents(["W 200FC=AA"], ["W 200FC=BB"]);
        Assert.Null(frame.Difference);
        Assert.Single(frame.Notes);
        // The push margin reaches 8 bytes below the lowest SP.
        Assert.True(frame.InFrame(0x200F4));
        Assert.False(frame.InFrame(0x200F3));
        Comparison caller = new(Entry, lowestStack: 0xFC);
        caller.CompareEvents(["W 20100=AA"], ["W 20100=BB"]);
        Assert.NotNull(caller.Difference);
    }

    [Fact]
    public void CutLogsCompareUpToTheLastOtherEventBothKept() {
        // The original made a frame-region write the lifted copy did not, so its log was cut one event earlier.
        (List<string> original, List<string> lifted) = Comparison.CommonKeptEvents(
            ["W 200FC=AA", "INT 21", "W 00500=01"], ["INT 21", "W 00500=01", "INT 10"]);
        Assert.Equal(["W 200FC=AA", "INT 21"], original);
        Assert.Equal(["INT 21"], lifted);
        Comparison comparison = new(Entry, lowestStack: 0xFC);
        comparison.CompareEvents(original, lifted);
        Assert.Null(comparison.Difference);
        Assert.Single(comparison.Notes);
    }

    [Fact]
    public void MemoryAtTheEndDiffersOutsideTheFrameOrOnlyInsideIt() {
        byte[] original = new byte[0x30000];
        byte[] lifted = new byte[0x30000];
        lifted[0x200FD] = 1;
        Comparison inFrame = new(Entry, lowestStack: 0xFC);
        inFrame.CompareMemory(original, lifted, frameOnlyAsNote: true);
        Assert.Null(inFrame.Difference);
        Assert.Equal("memory at the end differs in 1 bytes of the frame region", Assert.Single(inFrame.Notes));
        lifted[0x00500] = 1;
        Comparison outside = new(Entry, lowestStack: 0xFC);
        outside.CompareMemory(original, lifted, frameOnlyAsNote: true);
        Assert.Equal("memory at the end differs at 00500: 00/01", outside.Difference);
    }

    [Theory]
    [InlineData(new byte[] { 1, 2 }, new byte[] { 1, 2 }, null)]
    [InlineData(new byte[] { 1, 2 }, new byte[] { 1, 3 }, "page 0 of EMS handle 1 differs at the end at 0001: 02/03")]
    [InlineData(new byte[] { 1 }, new byte[] { 1, 0, 5 }, "page 0 of EMS handle 1 differs at the end at 0002: 00/05")]
    [InlineData(new byte[] { 1, 0, 5 }, new byte[] { 1 }, "page 0 of EMS handle 1 differs at the end at 0002: 05/00")]
    [InlineData(new byte[] { }, new byte[] { 5 }, "page 0 of EMS handle 1 differs at the end at 0000: 00/05")]
    public void EmsPagesCompareInFullThoughTheirStateLeavesOutTheZerosAtTheEnd(byte[] original, byte[] lifted, string? difference) {
        static EmsState State(byte[] content) => new([new EmmPageState(0, content)], [new EmmHandleState(1, "", false, [0])], [0], []);
        Comparison comparison = new(new Registers(), 0);
        comparison.CompareExpandedMemory(State(original), State(lifted));
        Assert.Equal(difference, comparison.Difference);
    }

    [Fact]
    public void RegistersCompareInFullAndFlagsUnderTheMask() {
        Registers original = new() { Eax = 7, Flags = 0x0002 };
        Assert.Empty(Registers.Differences(original, original with { Flags = 0x8002 }, CaseRunner.FlagMask));
        Assert.Equal(["EAX 7/8", "FLAGS 0/1"], Registers.Differences(original, original with { Eax = 8, Flags = 0x0003 }, CaseRunner.FlagMask));
    }
}

public sealed class InventoryUpdateTests {
    // start, method, cases, agree, disagree, original failures, branch outcomes, reached, unreached,
    // indirect jumps, decode problem, then five columns the states do not depend on, and the reached outcomes
    private static string[] Report(string method = "f_1000_0010_10010", int cases = 2, int agree = 2, int failures = 0,
        int outcomes = 2, int reached = 2, string indirect = "", string decode = "", string unreachedOutcomes = "", string reachedOutcomes = "") =>
        ["1000:0010", method, $"{cases}", $"{agree}", $"{cases - agree}", $"{failures}", $"{outcomes}", $"{reached}", unreachedOutcomes, indirect, decode, "", "", "0", "", "0", reachedOutcomes];

    [Fact]
    public void AFunctionWithoutAGeneratedMethodIsNone() {
        Assert.Equal("none", InventoryUpdate.Decide([Report(method: ""), Report(method: "")]).State);
    }

    [Fact]
    public void AFunctionWhoseOriginalCopyFailedIsStuck() {
        Assert.Equal("stuck", InventoryUpdate.Decide([Report(), Report(agree: 1, failures: 1)]).State);
    }

    [Theory]
    [InlineData(2, 2, 2, "", "")]
    [InlineData(2, 1, 2, "", "")]
    [InlineData(2, 2, 1, "", "")]
    [InlineData(2, 2, 2, "1000:0012", "")]
    [InlineData(2, 2, 2, "", "the body does not decode to its end")]
    [InlineData(0, 0, 0, "", "")]
    public void AGeneratedFunctionIsLiftedWhileTheComparisonHasGaps(int cases, int agree, int reached, string indirect, string decode) {
        Assert.NotEmpty(InventoryUpdate.ComparisonGaps);
        Assert.Equal("lifted", InventoryUpdate.Decide([Report(cases: cases, agree: agree, reached: reached, indirect: indirect, decode: decode)]).State);
    }

    [Fact]
    public void AFunctionIsVerifiedOnlyByOneRecordingThatReachedEveryBranchWhenNoneDisagrees() {
        static string State(params string[][] reports) => InventoryUpdate.Decide(reports, hasGaps: false).State;
        Assert.Equal("verified", State(Report()));
        Assert.Equal("verified", State(Report(reached: 1), Report()));
        // A recording that never ran the function says nothing about it.
        Assert.Equal("verified", State(Report(method: "", cases: 0, agree: 0, outcomes: 0, reached: 0), Report()));
        // Each recording's generated code was checked on one of the two outcomes, and neither on both.
        Assert.Equal("lifted", State(
            Report(reached: 1, reachedOutcomes: "1000:0012:taken", unreachedOutcomes: "1000:0012:not-taken"),
            Report(reached: 1, reachedOutcomes: "1000:0012:not-taken", unreachedOutcomes: "1000:0012:taken")));
        Assert.Equal("lifted", State(Report(), Report(agree: 1)));
    }

    [Fact]
    public void AFunctionWhoseCodeAnotherRecordingChangedIsNotVerified() {
        static string State(params string[][] reports) => InventoryUpdate.Decide(reports, hasGaps: false).State;
        string both = "1000:0012:taken 1000:0012:not-taken";
        string[] whole = Report(reachedOutcomes: both);
        Assert.Equal("verified", State(whole, Report(reached: 1, reachedOutcomes: "1000:0012:taken", unreachedOutcomes: "1000:0012:not-taken")));
        // The other recording's code has a branch that the whole one's does not.
        Assert.Equal("lifted", State(whole, Report(outcomes: 4, reached: 3,
            reachedOutcomes: both + " 1000:0018:taken", unreachedOutcomes: "1000:0018:not-taken")));
        Assert.Equal("lifted", State(whole, Report(reachedOutcomes: both, indirect: "1000:0020")));
        Assert.Equal("lifted", State(whole, Report(reachedOutcomes: both, decode: "1000:0020 does not decode")));
    }

    [Fact]
    public void RecordingsAddUpTheirCasesAndTheBranchesTheyReached() {
        CombinedFunction function = CombinedFunction.Of("1000:0010", [
            ("walk", Report(cases: 3, agree: 3, reached: 1, reachedOutcomes: "1000:0012:taken", unreachedOutcomes: "1000:0012:not-taken")),
            ("talk", Report(cases: 2, agree: 1, outcomes: 4, reached: 1, reachedOutcomes: "1000:0012:not-taken", unreachedOutcomes: "1000:0012:taken 1000:0018:taken 1000:0018:not-taken")),
            ("idle", Report(method: "", cases: 0, agree: 0, outcomes: 0, reached: 0))]);
        Assert.Equal("walk:3 talk:2", function.Recordings);
        Assert.Equal((5, 4, 1), (function.Cases, function.Agreeing, function.Disagreeing));
        Assert.Equal(2, function.Reached);
        Assert.Equal(["1000:0018:not-taken", "1000:0018:taken"], function.Unreached);
        Assert.False(function.FullyCovered);
    }

    [Fact]
    public void ACombinedFunctionIsFullyCoveredOnlyWhenItsBranchesAreAllKnown() {
        static CombinedFunction Combined(string indirect = "", string decode = "") => CombinedFunction.Of("1000:0010", [
            ("walk", Report(reached: 1, reachedOutcomes: "1000:0012:taken", unreachedOutcomes: "1000:0012:not-taken")),
            ("talk", Report(reached: 1, reachedOutcomes: "1000:0012:not-taken", unreachedOutcomes: "1000:0012:taken", indirect: indirect, decode: decode))]);
        Assert.True(Combined().FullyCovered);

        CombinedFunction jumps = Combined(indirect: "1000:0020");
        Assert.Empty(jumps.Unreached);
        Assert.Equal(["1000:0020"], jumps.IndirectJumps);
        Assert.False(jumps.FullyCovered);

        CombinedFunction stopped = Combined(decode: "0170:0020 does not decode");
        Assert.Empty(stopped.Unreached);
        Assert.Equal(["talk: 0170:0020 does not decode"], stopped.DecodeProblems);
        Assert.False(stopped.FullyCovered);
    }
}
