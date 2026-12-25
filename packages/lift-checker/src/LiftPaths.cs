namespace RefurbishedDinosaurs.LiftChecker;

/// <summary>
/// Where the lift's files are: the inventory and its provenance file in the restoration's
/// checkout, under coverage/&lt;build&gt;/ as the work protocol places them, and the cases,
/// generated code and reports in GAME_DIR/lift/.
/// </summary>
internal sealed class LiftPaths {
    private LiftPaths(string repository, string gameDir) {
        Repository = repository;
        GameDir = gameDir;
    }

    public string Repository { get; }
    public string GameDir { get; }
    public string LiftRoot => Path.Join(GameDir, "lift");

    /// <summary>Checks that both folders exist. <paramref name="repository"/> defaults to the current directory.</summary>
    public static LiftPaths Create(string? repository, string gameDir) {
        string root = Path.GetFullPath(repository ?? Directory.GetCurrentDirectory());
        if (!Directory.Exists(Path.Join(root, "coverage"))) {
            throw new DirectoryNotFoundException($"{root} has no coverage folder; run in the restoration's checkout or give --repository");
        }
        string game = Path.GetFullPath(gameDir);
        if (!Directory.Exists(game)) {
            throw new DirectoryNotFoundException($"GAME_DIR {game} does not exist");
        }
        return new LiftPaths(root, game);
    }

    public string InventoryPath(LiftConfig config) => Path.Join(Repository, "coverage", config.Build, config.InventoryFile + ".tsv");
    public string ProvenancePath(LiftConfig config) => Path.Join(Repository, "coverage", config.Build, config.InventoryFile + ".provenance.tsv");
    public string Cases(LiftConfig config) => Path.Join(LiftRoot, "cases", config.FileKey);
    public string Generated(LiftConfig config) => Path.Join(LiftRoot, "generated", config.FileKey);
    public string Reports(LiftConfig config) => Path.Join(LiftRoot, "reports", config.FileKey);

    /// <summary>What <c>inventory</c> found over all the recordings it was given.</summary>
    public string CombinedReport(LiftConfig config) => Path.Join(LiftRoot, "reports", config.ProgramKey + ".combined.tsv");
}
