namespace RefurbishedDinosaurs.LiftChecker;

using System.Reflection;
using System.Text.Json;

/// <summary>
/// The revisions the lift states depend on, as this build of the checker knows them: its own
/// version, and the Spice86 commit it was built against, which runs the record and check and
/// generates the C#.
/// </summary>
internal static class Revisions {
    /// <summary>The file in the generated code's folder that names who generated it.</summary>
    public const string GeneratedProvenanceFile = "lift-provenance.json";

    public static string Checker { get; } = "RefurbishedDinosaurs.LiftChecker " + InformationalVersion();

    public static string Spice86 { get; } = Metadata("Spice86Repository") + "@" + Metadata("Spice86Commit");

    /// <summary>
    /// Writes the generator's revision beside the generated code that <c>record</c> copied, and for a
    /// program that another one started, where it was loaded and which of its functions ran.
    /// </summary>
    public static void WriteGenerated(string generatedDirectory, LiftConfig config, string? loadSegment = null, IReadOnlyDictionary<string, int[]>? enteredFunctions = null) {
        GeneratedProvenance provenance = new() { Generator = Spice86, Recorder = Checker, Build = config.Build, Sha256 = config.Sha256,
            LoadSegment = loadSegment, EnteredFunctions = enteredFunctions };
        File.WriteAllText(Path.Join(generatedDirectory, GeneratedProvenanceFile), JsonSerializer.Serialize(provenance, Json.Options));
    }

    /// <summary>Reads the generator's revision, which <c>record</c> wrote beside the generated code.</summary>
    public static GeneratedProvenance ReadGenerated(string generatedDirectory) {
        string path = Path.Join(generatedDirectory, GeneratedProvenanceFile);
        if (!File.Exists(path)) {
            throw new FileNotFoundException($"{path} is missing, so the generator's revision is unknown: run record again");
        }
        return JsonSerializer.Deserialize<GeneratedProvenance>(File.ReadAllText(path), Json.Options)
            ?? throw new InvalidDataException($"{path} is empty");
    }

    private static string InformationalVersion() =>
        typeof(Revisions).Assembly.GetCustomAttribute<AssemblyInformationalVersionAttribute>()?.InformationalVersion ?? "unknown";

    private static string Metadata(string key) =>
        typeof(Revisions).Assembly.GetCustomAttributes<AssemblyMetadataAttribute>().FirstOrDefault(attribute => attribute.Key == key)?.Value
        ?? throw new InvalidOperationException($"the build did not record {key}");
}

/// <summary>Who generated the C# in a generated folder.</summary>
internal sealed class GeneratedProvenance {
    /// <summary>The Spice86 that generated it, as repository@commit.</summary>
    public required string Generator { get; init; }

    /// <summary>The checker that ran the record.</summary>
    public required string Recorder { get; init; }

    /// <summary>The build ID of the config the program was recorded with.</summary>
    public required string Build { get; init; }

    /// <summary>The SHA-256 of the recorded program.</summary>
    public required string Sha256 { get; init; }

    /// <summary>The segment, in hex, a program that another one started was loaded at. Null for the started program.</summary>
    public string? LoadSegment { get; init; }

    /// <summary>
    /// The inventory functions that ran in a program that another one started, each with the ids Spice86 gave
    /// the instructions it was entered at. The generated code also has
    /// methods of the other programs, at the same addresses, so a method stands for a function of this
    /// program only when the function is listed here. A function that the program only ran on into, from
    /// the instruction before it, has no method of its own and is not listed. When several programs called
    /// a function at one address, the generator puts the id into each method's name. Null for the started
    /// program.
    /// </summary>
    public IReadOnlyDictionary<string, int[]>? EnteredFunctions { get; init; }

    /// <summary>
    /// Refuses files of another program: the folders in GAME_DIR/lift are named after the inventory
    /// file, which two builds of a game can share.
    /// </summary>
    public static void RequireSameProgram(string path, string build, string sha256, LiftConfig config, string command) {
        if (build != config.Build || sha256 != config.Sha256) {
            throw new InvalidDataException(
                $"{path} is about {build} with SHA-256 {sha256}, not the config's {config.Build} with {config.Sha256}: run {command} again with this config");
        }
    }
}
