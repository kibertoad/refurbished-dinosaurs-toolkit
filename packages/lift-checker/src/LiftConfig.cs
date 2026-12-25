namespace RefurbishedDinosaurs.LiftChecker;

using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;

using Spice86.Core.Emulator.Devices.Input.Keyboard;
using Spice86.Shared.Emulator.Mouse;

/// <summary>One executable the lift covers, read from a JSON file the restoration keeps.</summary>
internal sealed partial class LiftConfig {
    /// <summary>The build ID, such as BLD-CD-DE-1.0.</summary>
    public required string Build { get; init; }

    /// <summary>The inventory's path under coverage/&lt;build&gt;/ without .tsv, such as @CD/MAIN.EXE.</summary>
    public required string InventoryFile { get; init; }

    /// <summary>
    /// The name of this recording, for a program with several configs: each name has its own cases,
    /// generated code and reports, and <c>inventory</c> combines the configs it is given. Null for a
    /// program with one config.
    /// </summary>
    public string? Recording { get; init; }

    /// <summary>The SHA-256 of <see cref="ProgramUnderCheck"/>, in lower-case hex; the run refuses any other file.</summary>
    public required string Sha256 { get; init; }

    /// <summary>The segment the inventory's MZ notation loads the image at (Ghidra's default is 1000).</summary>
    public required string InventoryLoadSegment { get; init; }

    /// <summary>How the run's C: folder is made.</summary>
    public required DriveLayout DriveC { get; init; }

    /// <summary>The program to start, relative to the C: folder.</summary>
    public required string StartProgram { get; init; }

    /// <summary>
    /// The program the inventory covers, relative to the C: folder, when <see cref="StartProgram"/> is
    /// another one that starts it through DOS. Null when the two are the same.
    /// </summary>
    public string? CheckedProgram { get; init; }

    /// <summary>The SHA-256 of <see cref="StartProgram"/>, required with <see cref="CheckedProgram"/>.</summary>
    public string? StartProgramSha256 { get; init; }

    /// <summary>The drive letter the CD image given with --cd is mounted at, or null for a run without a CD.</summary>
    public string? CdDrive { get; init; }

    /// <summary>Spice86 options added to the ones the tool always gives.</summary>
    public string[] Spice86Arguments { get; init; } = [];

    /// <summary>Emulated cycles per emulated second; Spice86's cycle clock makes the run repeatable.</summary>
    public long InstructionTimeScale { get; init; } = 20_000_000;

    /// <summary>The emulated clock's start, so the dates the program reads repeat too.</summary>
    public string ClockStartTime { get; init; } = "1995-06-01T12:00:00Z";

    /// <summary>The record run ends at this cycle.</summary>
    public required long StopAfterCycles { get; init; }

    /// <summary>Cases kept per function.</summary>
    public int CasesPerFunction { get; init; } = 8;

    /// <summary>The input script, by cycle.</summary>
    public InputStep[] Input { get; init; } = [];

    /// <summary>
    /// Emulated CPU cycles (one per instruction, a REP string instruction counting once) the check
    /// runs one copy for before it counts the case as not returning. Required, so a case's outcome
    /// depends on the config and never on the host's speed.
    /// </summary>
    public required long CycleLimitPerCase { get; init; }

    /// <summary>Where the value of <see cref="CycleLimitPerCase"/> comes from: a measurement, or why there is none yet.</summary>
    public required string CycleLimitPerCaseBasis { get; init; }

    public static LiftConfig Load(string path) {
        string text = File.ReadAllText(path);
        LiftConfig config = JsonSerializer.Deserialize<LiftConfig>(text, Json.Options)
            ?? throw new InvalidDataException($"{path} is empty");
        if (config.Recording is { } recording && !RecordingName().IsMatch(recording)) {
            throw new InvalidDataException($"{path}: recording is '{recording}', and can have only lower-case letters, digits and hyphens, with a letter or digit first");
        }
        foreach (InputStep step in config.Input) {
            if (step.Problem is { } problem) {
                throw new InvalidDataException($"{path}: the input step at cycle {step.Cycle} {problem}");
            }
        }
        if ((config.CheckedProgram is null) != (config.StartProgramSha256 is null)) {
            throw new InvalidDataException($"{path}: checkedProgram and startProgramSha256 need each other");
        }
        // Spice86 keeps COMMAND.COM and its other own programs on Z:, which a CD there would replace.
        if (config.CdDrive is { } drive && (drive.Length != 1 || char.ToUpperInvariant(drive[0]) is < 'D' or > 'Y')) {
            throw new InvalidDataException($"{path}: cdDrive is '{drive}', not a letter from D to Y");
        }
        if (config.CdDrive is not null && config.StartProgram.EndsWith(".BAT", StringComparison.OrdinalIgnoreCase)) {
            // Spice86 runs the batch file up to its first program while it creates the machine, before a CD can be mounted.
            throw new InvalidDataException($"{path}: startProgram is a batch file, whose first commands would run before the CD at cdDrive is mounted: name the program it starts instead");
        }
        return config;
    }

    /// <summary>The program the inventory covers, relative to the C: folder.</summary>
    public string ProgramUnderCheck => CheckedProgram ?? StartProgram;

    public ushort InventorySegment => Convert.ToUInt16(InventoryLoadSegment, 16);

    /// <summary>The file name of the program's inventory file, for all its recordings.</summary>
    public string ProgramKey => InventoryFile.Replace('/', '_').Replace('@', '_');

    /// <summary>
    /// The folder name the cases, reports and generated code of this recording go under. The program's
    /// own part has no '@', so a recording's name cannot be taken for a part of it.
    /// </summary>
    public string FileKey => Recording is null ? ProgramKey : $"{ProgramKey}@{Recording}";

    /// <summary>How messages and reports name this recording.</summary>
    public string RecordingLabel => Recording ?? UnnamedLabel;

    /// <summary>The label of a recording whose config has no name.</summary>
    public const string UnnamedLabel = "(unnamed)";

    [GeneratedRegex(@"\A[a-z0-9][a-z0-9-]*\z")]
    private static partial Regex RecordingName();
}

internal sealed class DriveLayout {
    /// <summary>Folders of this GAME_DIR directory are copied to C:, except <see cref="SkipFolders"/>.</summary>
    public required string FoldersFrom { get; init; }

    public string[] SkipFolders { get; init; } = [];

    /// <summary>Single files copied to C:, source relative to GAME_DIR.</summary>
    public FileCopy[] Files { get; init; } = [];

    /// <summary>Where the installation folder (given with --installed) goes on C:.</summary>
    public required string InstallationTo { get; init; }

    /// <summary>Files copied from inside the installation folder, source relative to it.</summary>
    public FileCopy[] InstallationFiles { get; init; } = [];
}

internal sealed class FileCopy {
    public required string From { get; init; }
    public required string To { get; init; }
}

/// <summary>One input event at a cycle. Exactly one of the event fields is set.</summary>
internal sealed class InputStep {
    public required long Cycle { get; init; }

    /// <summary>A Spice86 PcKeyboardKey name, pressed or released as <see cref="Pressed"/> says.</summary>
    public string? Key { get; init; }

    /// <summary>A mouse position as a share of the screen, x then y.</summary>
    public double[]? MouseMove { get; init; }

    /// <summary>Left, Right or Middle, pressed or released as <see cref="Pressed"/> says.</summary>
    public string? MouseButton { get; init; }

    public bool Pressed { get; init; }

    /// <summary>A name for a frame saved at this cycle (record --frames only).</summary>
    public string? Frame { get; init; }

    /// <summary>What is wrong with the step, or null. Checked before a run, which would only fail at the step's cycle.</summary>
    [JsonIgnore]
    public string? Problem {
        get {
            int events = (Key is null ? 0 : 1) + (MouseMove is null ? 0 : 1) + (MouseButton is null ? 0 : 1);
            if (events > 1 || (events == 0 && Frame is null)) {
                return "must have one of key, mouseMove and mouseButton, or a frame";
            }
            if (Key is not null && !Enum.TryParse(Key, ignoreCase: true, out PcKeyboardKey _)) {
                return $"has the key '{Key}', which is no PcKeyboardKey name";
            }
            if (MouseButton is not null && !Enum.TryParse(MouseButton, ignoreCase: true, out MouseButton _)) {
                return $"has the mouse button '{MouseButton}', which is not Left, Right or Middle";
            }
            return MouseMove is null or { Length: 2 } ? null : "has a mouseMove without exactly an x and a y";
        }
    }
}

internal static class Json {
    public static readonly JsonSerializerOptions Options = new() {
        // Revisions such as "1.0.0+abc" stay readable in the reports.
        Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping,
        PropertyNamingPolicy = JsonNamingPolicy.CamelCase,
        WriteIndented = true,
        DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull,
        ReadCommentHandling = JsonCommentHandling.Skip,
    };
}
