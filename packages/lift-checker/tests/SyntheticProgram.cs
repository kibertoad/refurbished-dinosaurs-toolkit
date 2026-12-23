namespace RefurbishedDinosaurs.LiftChecker.Tests;

using System.Security.Cryptography;
using System.Text.Json;

/// <summary>
/// A real-mode DOS program assembled by hand, with a restoration checkout, a GAME_DIR and an
/// installation around it. The program asks DOS for its version, calls one function,
/// calls a second one, and then waits in a loop until the record run stops it. The function doubles
/// AX and either increments it (below 10) or stores it at DS:0040, so its calls take the two
/// ways of its one branch. The second function asks for the version again, calls the first, and ends
/// with a jump into it.
/// </summary>
internal sealed class SyntheticProgram : IDisposable {
    /// <summary>The function's start in the inventory's notation.</summary>
    public const string FunctionStart = "1000:0014";

    /// <summary>The start of the function that makes an interrupt, a call and a jump.</summary>
    public const string CallerStart = "1000:002A";

    public static readonly byte[] Code = [
        0x0E,             // 00 push cs
        0x1F,             // 01 pop ds
        0xB4, 0x30,       // 02 mov ah,30h
        0xCD, 0x21,       // 04 int 21h, the DOS version
        0xB8, 0x03, 0x00, // 06 mov ax,3
        0xE8, 0x08, 0x00, // 09 call 0014
        0xB8, 0x07, 0x00, // 0C mov ax,7
        0xE8, 0x18, 0x00, // 0F call 002A
        0xEB, 0xFE,       // 12 jmp 0012
        0x55,             // 14 push bp
        0x89, 0xE5,       // 15 mov bp,sp
        0x01, 0xC0,       // 17 add ax,ax
        0x3D, 0x0A, 0x00, // 19 cmp ax,10
        0x72, 0x05,       // 1C jb 0023
        0xA3, 0x40, 0x00, // 1E mov [0040],ax
        0xEB, 0x01,       // 21 jmp 0024
        0x40,             // 23 inc ax
        0x5D,             // 24 pop bp
        0xC3,             // 25 ret
        0x90, 0xC3,       // 26 nop; ret, never run
        0x90, 0xC3,       // 28 nop; ret, never run
        0xB4, 0x30,       // 2A mov ah,30h
        0xCD, 0x21,       // 2C int 21h, the DOS version
        0xB8, 0x04, 0x00, // 2E mov ax,4
        0xE8, 0xE0, 0xFF, // 31 call 0014
        0xB8, 0x07, 0x00, // 34 mov ax,7
        0xEB, 0xDB,       // 37 jmp 0014
    ];

    public SyntheticProgram() {
        Root = Path.Join(Path.GetTempPath(), "lift-checker-tests", Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(Path.Join(GameDir, "disc", "DATA"));
        Directory.CreateDirectory(Installed);
        Directory.CreateDirectory(Path.GetDirectoryName(InventoryPath)!);
        Executable = BuildExecutable();
        File.WriteAllBytes(Path.Join(Installed, "PROG.EXE"), Executable);
        File.WriteAllText(InventoryPath,
            "start\tsize\tname\tout_of_scope\tranges\tlift\tlift_reason\n" +
            $"{FunctionStart}\t18\tdouble_it\t\t\tnone\t\n" +
            "1000:0026\t2\tnever_generated\t\t\tnone\t\n" +
            "1000:0028\t2\tleft_out\t\t\texcluded\tkept by hand\n" +
            $"{CallerStart}\t15\tcalls_and_jumps\t\t\tnone\t\n");
        File.WriteAllText(ProvenancePath, "xxh3\t0\n");
        WriteConfig(Convert.ToHexStringLower(SHA256.HashData(Executable)));
    }

    public string Root { get; }
    public string Repository => Path.Join(Root, "repo");
    public string GameDir => Path.Join(Root, "game");
    public string Installed => Path.Join(Root, "installed");
    public string Work => Path.Join(Root, "work");
    public string ConfigPath => Path.Join(Root, "config.json");
    public string InventoryPath => Path.Join(Repository, "coverage", "BLD-TEST-1.0", "PROG.EXE.tsv");
    public string ProvenancePath => Path.Join(Repository, "coverage", "BLD-TEST-1.0", "PROG.EXE.provenance.tsv");
    public string Generated => Path.Join(GameDir, "lift", "generated", "PROG.EXE");
    public string Reports => Path.Join(GameDir, "lift", "reports", "PROG.EXE");
    public byte[] Executable { get; }

    public void WriteConfig(string sha256) {
        var config = new {
            build = "BLD-TEST-1.0",
            inventoryFile = "PROG.EXE",
            sha256,
            inventoryLoadSegment = "1000",
            startProgram = "GAME/PROG.EXE",
            driveC = new { foldersFrom = "disc", installationTo = "GAME" },
            instructionTimeScale = 1_000_000,
            stopAfterCycles = 2_000_000,
            cycleLimitPerCase = 100_000,
            cycleLimitPerCaseBasis = "a synthetic program whose function takes ten instructions",
        };
        File.WriteAllText(ConfigPath, JsonSerializer.Serialize(config));
    }

    /// <summary>Runs the command line with the program's folders, and returns the exit code and what it printed.</summary>
    public (int Exit, string Output, string Error) Run(string command, params string[] extra) {
        List<string> args = [command, "--config", ConfigPath, "--game-dir", GameDir, "--repository", Repository];
        if (command is "record" or "check") {
            args.AddRange(["--installed", Installed, "--work", Work]);
        }
        args.AddRange(extra);
        StringWriter output = new();
        StringWriter error = new();
        int exit = Program.Run([.. args], output, error);
        return (exit, output.ToString(), error.ToString());
    }

    /// <summary>The rows of a report TSV, keyed by their first column, with the header's names.</summary>
    public static List<Dictionary<string, string>> ReadTsv(string path) {
        string[] lines = File.ReadAllLines(path);
        string[] header = lines[0].Split('\t');
        return lines.Skip(1).Where(line => line.Length > 0)
            .Select(line => header.Zip(line.Split('\t')).ToDictionary(pair => pair.First, pair => pair.Second))
            .ToList();
    }

    /// <summary>Copies the whole fixture, recorded files included, to a new root.</summary>
    public SyntheticProgram CopyTo() {
        SyntheticProgram copy = new();
        Directory.Delete(copy.Root, recursive: true);
        CopyDirectory(Root, copy.Root);
        return copy;
    }

    public void Dispose() {
        try {
            Directory.Delete(Root, recursive: true);
        } catch (IOException) {
            // A file the emulator still holds; the temporary folder is cleaned later.
        }
    }

    private static byte[] BuildExecutable() {
        byte[] code = new byte[0x50];
        Code.CopyTo(code, 0);
        int size = 0x20 + code.Length;
        byte[] image = new byte[size];
        using (BinaryWriter writer = new(new MemoryStream(image))) {
            writer.Write((byte)'M');
            writer.Write((byte)'Z');
            writer.Write((ushort)(size % 512)); // bytes on the last page
            writer.Write((ushort)((size + 511) / 512)); // pages
            writer.Write((ushort)0); // relocations
            writer.Write((ushort)2); // header paragraphs
            writer.Write((ushort)0x1000); // minimum extra paragraphs: a 64 KiB segment for the stack
            writer.Write((ushort)0xFFFF); // maximum extra paragraphs
            writer.Write((ushort)0); // SS
            writer.Write((ushort)0xFFFE); // SP
            writer.Write((ushort)0); // checksum
            writer.Write((ushort)0); // IP
            writer.Write((ushort)0); // CS
            writer.Write((ushort)0x1C); // relocation table
        }
        code.CopyTo(image, 0x20);
        return image;
    }

    private static void CopyDirectory(string from, string to) {
        Directory.CreateDirectory(to);
        foreach (string file in Directory.GetFiles(from)) {
            File.Copy(file, Path.Join(to, Path.GetFileName(file)));
        }
        foreach (string directory in Directory.GetDirectories(from)) {
            CopyDirectory(directory, Path.Join(to, Path.GetFileName(directory)));
        }
    }
}
