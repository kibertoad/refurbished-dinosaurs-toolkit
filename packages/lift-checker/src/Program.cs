namespace RefurbishedDinosaurs.LiftChecker;

/// <summary>
/// The lift checker: record cases from a run of the original in Spice86, check the generated C#
/// against the original on them, and write the lift states into the inventory.
/// </summary>
internal static class Program {
    private const string Usage = """
        Usage:
          dinorefurb-lift record --config <file> --game-dir <dir> --installed <dir> --work <dir> [--cd <image>] [--frames <dir>] [--repository <dir>]
          dinorefurb-lift check --config <file> --game-dir <dir> --installed <dir> --work <dir> [--cd <image>] [--function SSSS:OOOO] [--repository <dir>]
          dinorefurb-lift inventory --config <file> [--config <file> ...] --game-dir <dir> [--repository <dir>]
          dinorefurb-lift version

        --repository is the restoration's checkout (default: the current directory); the inventory is
        coverage/<build>/<inventoryFile>.tsv in it. Cases, the generated code and the reports go to
        <game-dir>/lift/; the run's C: folder and Spice86's dump go to --work. --cd is the CD image
        (.cue, .iso) for the config's cdDrive, and is only read. A program with several recordings has a
        config for each; inventory takes all of them and combines their reports.
        """;

    public static int Main(string[] args) => Run(args, Console.Out, Console.Error);

    /// <summary>Runs one command. Exit code 0 on success, 1 when the command failed, 2 for a usage error.</summary>
    public static int Run(string[] args, TextWriter output, TextWriter error) {
        if (args.Length == 0) {
            error.WriteLine(Usage);
            return 2;
        }
        if (args is ["version"]) {
            output.WriteLine($"checker {Revisions.Checker}");
            output.WriteLine($"spice86 {Revisions.Spice86}");
            return 0;
        }
        string[]? known = args[0] switch {
            "record" => ["config", "game-dir", "installed", "work", "cd", "frames", "repository"],
            "check" => ["config", "game-dir", "installed", "work", "cd", "function", "repository"],
            "inventory" => ["config", "game-dir", "repository"],
            _ => null,
        };
        if (known is null) {
            error.WriteLine(Usage);
            return 2;
        }
        Dictionary<string, string> options = [];
        List<string> configPaths = [];
        for (int i = 1; i < args.Length; i++) {
            if (!args[i].StartsWith("--", StringComparison.Ordinal) || !known.Contains(args[i][2..]) || i + 1 >= args.Length) {
                error.WriteLine($"unexpected argument {args[i]}");
                error.WriteLine(Usage);
                return 2;
            }
            string name = args[i][2..];
            options[name] = args[++i];
            if (name == "config") {
                configPaths.Add(args[i]);
            }
        }
        if (configPaths.Count > 1 && args[0] != "inventory") {
            error.WriteLine($"{args[0]} takes one --config");
            error.WriteLine(Usage);
            return 2;
        }
        try {
            LiftConfig config = LiftConfig.Load(Required(options, "config"));
            LiftPaths paths = LiftPaths.Create(options.GetValueOrDefault("repository"), Required(options, "game-dir"));
            switch (args[0]) {
                case "record":
                    new Recorder(config, paths, options.GetValueOrDefault("frames"))
                        .Run(Required(options, "installed"), Required(options, "work"), options.GetValueOrDefault("cd"));
                    break;
                case "check":
                    new Checker(config, paths)
                        .Run(Required(options, "installed"), Required(options, "work"), options.GetValueOrDefault("function"), options.GetValueOrDefault("cd"));
                    break;
                default:
                    InventoryUpdate.Run([.. configPaths.Select(LiftConfig.Load)], paths, output);
                    break;
            }
            return 0;
        } catch (UsageException exception) {
            error.WriteLine(exception.Message);
            error.WriteLine(Usage);
            return 2;
        } catch (Exception exception) when (exception is ArgumentException or IOException or InvalidDataException
            or FormatException or OverflowException or UnauthorizedAccessException or System.Text.Json.JsonException) {
            error.WriteLine(exception.Message);
            return 1;
        } catch (Exception exception) when (exception is not OutOfMemoryException) {
            // Spice86 stopped on something it does not support, or the checker has a bug: the trace tells which.
            error.WriteLine(exception);
            return 1;
        }
    }

    private static string Required(Dictionary<string, string> options, string name) =>
        options.TryGetValue(name, out string? value) ? value : throw new UsageException($"--{name} is required");

    private sealed class UsageException(string message) : Exception(message);
}
