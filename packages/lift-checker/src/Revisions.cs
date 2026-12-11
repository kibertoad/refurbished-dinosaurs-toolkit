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

    /// <summary>Writes the generator's revision beside the generated code that <c>record</c> copied.</summary>
    public static void WriteGenerated(string generatedDirectory) {
        GeneratedProvenance provenance = new() { Generator = Spice86, Recorder = Checker };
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
}
