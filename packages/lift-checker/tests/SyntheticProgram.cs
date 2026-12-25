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

    /// <summary>
    /// A program whose functions reach each other without a call and change under the checker: one
    /// calls a function and then runs on into the next function's first instruction, an INT; and one
    /// whose first instruction the program patches between two calls of it.
    /// </summary>
    public static readonly byte[] TransfersCode = [
        0x0E,                         // 00 push cs
        0x1F,                         // 01 pop ds
        0xE8, 0x1F, 0x00,             // 02 call 0024
        0xE8, 0x1F, 0x00,             // 05 call 0027
        0xE8, 0x29, 0x00,             // 08 call 0034
        0xC6, 0x06, 0x34, 0x00, 0x48, // 0B mov byte [0034],48h: inc ax becomes dec ax
        0xE8, 0x21, 0x00,             // 10 call 0034
        0xEB, 0xFE,                   // 13 jmp 0013
        0x90, 0x90, 0x90, 0x90, 0x90, // 15 never run
        0x90, 0x90, 0x90, 0x90, 0x90, // 1A never run
        0x90, 0x90, 0x90, 0x90, 0x90, // 1F never run
        0xE8, 0x09, 0x00,             // 24 call 0030, then on into 0027
        0xCD, 0x21,                   // 27 int 21h, the DOS version
        0xE8, 0x04, 0x00,             // 29 call 0030
        0xC3,                         // 2C ret
        0x90, 0x90, 0x90,             // 2D never run
        0xB4, 0x30,                   // 30 mov ah,30h
        0xC3,                         // 32 ret
        0x90,                         // 33 never run
        0x40,                         // 34 inc ax, later dec ax
        0xC3,                         // 35 ret
    ];

    /// <summary>The inventory rows of <see cref="TransfersCode"/>.</summary>
    public const string TransfersRows =
        "1000:0024\t3\tcalls_and_runs_on\t\t\tnone\t\n" +
        "1000:0027\t6\tstarts_with_int\t\t\tnone\t\n" +
        "1000:0030\t3\tsets_ah\t\t\tnone\t\n" +
        "1000:0034\t2\tpatched\t\t\tnone\t\n";

    /// <summary>
    /// A program with the transfers the generator prints in a form of their own: two functions that
    /// jump to each other, a call whose callee returns past inline data, an INTO that is taken, a
    /// divide error, and an instruction inside a function that the program patches into a call.
    /// </summary>
    public static readonly byte[] DetoursCode = [
        0x0E, 0x1F,                               // 00 push cs; pop ds
        0x33, 0xDB,                               // 02 xor bx,bx
        0x8E, 0xC3,                               // 04 mov es,bx
        0x26, 0xC7, 0x06, 0x10, 0x00, 0x80, 0x00, // 06 mov word es:[0010],0080: the vector of INTO
        0x26, 0x8C, 0x0E, 0x12, 0x00,             // 0D mov es:[0012],cs
        0xB9, 0x03, 0x00,                         // 12 mov cx,3
        0xE8, 0x28, 0x00,                         // 15 call 0040
        0xB9, 0x02, 0x00,                         // 18 mov cx,2
        0xE8, 0x28, 0x00,                         // 1B call 0046
        0xE8, 0x2F, 0x00,                         // 1E call 0050
        0xE8, 0x3C, 0x00,                         // 21 call 0060
        0xE8, 0x49, 0x00,                         // 24 call 0070
        0xC6, 0x06, 0x71, 0x00, 0xE8,             // 27 mov byte [0071],E8h: mov cx becomes call
        0xE8, 0x41, 0x00,                         // 2C call 0070
        0x26, 0xC7, 0x06, 0x00, 0x00, 0x90, 0x00, // 2F mov word es:[0000],0090: the vector of a divide error
        0x26, 0x8C, 0x0E, 0x02, 0x00,             // 36 mov es:[0002],cs
        0xE8, 0x46, 0x00,                         // 3B call 0084
        0xEB, 0xFE,                               // 3E jmp 003E
        0x49,                                     // 40 dec cx
        0x74, 0x02,                               // 41 jz 0045
        0xEB, 0x01,                               // 43 jmp 0046
        0xC3,                                     // 45 ret
        0x40,                                     // 46 inc ax
        0xEB, 0xF7,                               // 47 jmp 0040
        0x90, 0x90, 0x90, 0x90, 0x90, 0x90, 0x90, // 49 never run
        0xE8, 0x27, 0x00,                         // 50 call 007A, which returns to 0055
        0x41, 0x42,                               // 53 inline data
        0x40,                                     // 55 inc ax
        0xE8, 0x1F, 0x00,                         // 56 call 0078
        0xC3,                                     // 59 ret
        0x90, 0x90, 0x90, 0x90, 0x90, 0x90,       // 5A never run
        0xB0, 0x7F,                               // 60 mov al,7Fh
        0x04, 0x01,                               // 62 add al,1
        0xCE,                                     // 64 into
        0xE8, 0x10, 0x00,                         // 65 call 0078
        0xC3,                                     // 68 ret
        0x90, 0x90, 0x90, 0x90, 0x90, 0x90, 0x90, // 69 never run
        0x90,                                     // 70 nop
        0xB9, 0x04, 0x00,                         // 71 mov cx,4, later call 0078
        0xC3,                                     // 74 ret
        0x90, 0x90, 0x90,                         // 75 never run
        0x40, 0xC3,                               // 78 inc ax; ret
        0x5E, 0x46, 0x46, 0x56, 0xC3,             // 7A pop si; inc si; inc si; push si; ret
        0x90,                                     // 7F never run
        0xCF,                                     // 80 iret
        0x90, 0x90, 0x90,                         // 81 never run
        0x32, 0xC9,                               // 84 xor cl,cl
        0xF6, 0xF1,                               // 86 div cl
        0xE8, 0xED, 0xFF,                         // 88 call 0078
        0xC3,                                     // 8B ret
        0x90, 0x90, 0x90, 0x90,                   // 8C never run
        0x55,                                     // 90 push bp
        0x89, 0xE5,                               // 91 mov bp,sp
        0x83, 0x46, 0x02, 0x02,                   // 93 add word [bp+2],2: past the div
        0x5D,                                     // 97 pop bp
        0xCF,                                     // 98 iret
    ];

    /// <summary>The inventory rows of <see cref="DetoursCode"/>.</summary>
    public const string DetoursRows =
        "1000:0040\t6\tcounts_down\t\t\tnone\t\n" +
        "1000:0046\t3\tjumps_back\t\t\tnone\t\n" +
        "1000:0050\t10\tcalls_with_inline_data\t\t\tnone\t\n" +
        "1000:0060\t9\toverflows\t\t\tnone\t\n" +
        "1000:0070\t5\tpatched_inside\t\t\tnone\t\n" +
        "1000:0078\t2\tincrements\t\t\tnone\t\n" +
        "1000:0084\t8\tdivides_by_zero\t\t\tnone\t\n";

    /// <summary>
    /// A program that uses expanded memory: one function maps the second of its two pages and counts in
    /// it, called with the first page mapped each time, and one allocates a page and returns its handle.
    /// </summary>
    public static readonly byte[] ExpandedMemoryCode = [
        0x0E, 0x1F,                   // 00 push cs; pop ds
        0xB4, 0x43,                   // 02 mov ah,43h: allocate
        0xBB, 0x02, 0x00,             // 04 mov bx,2
        0xCD, 0x67,                   // 07 int 67h
        0x89, 0x16, 0x80, 0x00,       // 09 mov [0080],dx
        0xB8, 0x00, 0x44,             // 0D mov ax,4400h: map at the start of the page frame
        0x33, 0xDB,                   // 10 xor bx,bx
        0xCD, 0x67,                   // 12 int 67h
        0xE8, 0x29, 0x00,             // 14 call 0040
        0x8B, 0x16, 0x80, 0x00,       // 17 mov dx,[0080]
        0xB8, 0x00, 0x44,             // 1B mov ax,4400h
        0x33, 0xDB,                   // 1E xor bx,bx
        0xCD, 0x67,                   // 20 int 67h
        0xE8, 0x1B, 0x00,             // 22 call 0040
        0xE8, 0x38, 0x00,             // 25 call 0060
        0xEB, 0xFE,                   // 28 jmp 0028
        0x90, 0x90, 0x90, 0x90, 0x90, 0x90, 0x90, 0x90, 0x90, 0x90, 0x90, // 2A never run
        0x90, 0x90, 0x90, 0x90, 0x90, 0x90, 0x90, 0x90, 0x90, 0x90, 0x90, // 35 never run
        0x8B, 0x16, 0x80, 0x00,       // 40 mov dx,[0080]
        0xB8, 0x00, 0x44,             // 44 mov ax,4400h
        0xBB, 0x01, 0x00,             // 47 mov bx,1
        0xCD, 0x67,                   // 4A int 67h
        0x06,                         // 4C push es
        0xB8, 0x00, 0xE0,             // 4D mov ax,E000h
        0x8E, 0xC0,                   // 50 mov es,ax
        0x26, 0xFF, 0x06, 0x00, 0x00, // 52 inc word es:[0000]
        0x26, 0x8B, 0x0E, 0x00, 0x00, // 57 mov cx,es:[0000]
        0x07,                         // 5C pop es
        0xC3,                         // 5D ret
        0x90, 0x90,                   // 5E never run
        0xB4, 0x43,                   // 60 mov ah,43h
        0xBB, 0x01, 0x00,             // 62 mov bx,1
        0xCD, 0x67,                   // 65 int 67h
        0xC3,                         // 67 ret
    ];

    /// <summary>The inventory rows of <see cref="ExpandedMemoryCode"/>.</summary>
    public const string ExpandedMemoryRows =
        "1000:0040\t30\tcounts_in_a_page\t\t\tnone\t\n" +
        "1000:0060\t8\tallocates\t\t\tnone\t\n";

    /// <summary>
    /// A program with a function that fills a page of expanded memory 14 times, which is more writes than
    /// the checker keeps, and then maps another page in its place.
    /// </summary>
    public static readonly byte[] ExpandedMemoryFillCode = [
        0x0E, 0x1F,                   // 00 push cs; pop ds
        0xB4, 0x43,                   // 02 mov ah,43h: allocate
        0xBB, 0x02, 0x00,             // 04 mov bx,2
        0xCD, 0x67,                   // 07 int 67h
        0x89, 0x16, 0x80, 0x00,       // 09 mov [0080],dx
        0xE8, 0x02, 0x00,             // 0D call 0012
        0xEB, 0xFE,                   // 10 jmp 0010
        0x8B, 0x16, 0x80, 0x00,       // 12 mov dx,[0080]
        0xB8, 0x00, 0x44,             // 16 mov ax,4400h: map at the start of the page frame
        0xBB, 0x01, 0x00,             // 19 mov bx,1
        0xCD, 0x67,                   // 1C int 67h
        0xB8, 0x00, 0xE0,             // 1E mov ax,E000h
        0x8E, 0xC0,                   // 21 mov es,ax
        0xBB, 0x0E, 0x00,             // 23 mov bx,14
        0xB0, 0x5A,                   // 26 mov al,5Ah
        0x33, 0xFF,                   // 28 xor di,di
        0xB9, 0x00, 0x40,             // 2A mov cx,4000h
        0xF3, 0xAA,                   // 2D rep stosb
        0x4B,                         // 2F dec bx
        0x75, 0xF6,                   // 30 jnz 0028
        0xB8, 0x00, 0x44,             // 32 mov ax,4400h
        0xCD, 0x67,                   // 35 int 67h, with bx 0
        0xC3,                         // 37 ret
    ];

    /// <summary>The inventory row of <see cref="ExpandedMemoryFillCode"/>.</summary>
    public const string ExpandedMemoryFillRows = "1000:0012\t38\tfills_a_page\t\t\tnone\t\n";

    private const string Rows =
        $"{FunctionStart}\t18\tdouble_it\t\t\tnone\t\n" +
        "1000:0026\t2\tnever_generated\t\t\tnone\t\n" +
        "1000:0028\t2\tleft_out\t\t\texcluded\tkept by hand\n" +
        $"{CallerStart}\t15\tcalls_and_jumps\t\t\tnone\t\n";

    public SyntheticProgram() : this(Code, Rows) {
    }

    public SyntheticProgram(byte[] code, string inventoryRows) {
        Root = Path.Join(Path.GetTempPath(), "lift-checker-tests", Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(Path.Join(GameDir, "disc", "DATA"));
        Directory.CreateDirectory(Installed);
        Directory.CreateDirectory(Path.GetDirectoryName(InventoryPath)!);
        Executable = BuildExecutable(code);
        File.WriteAllBytes(Path.Join(Installed, "PROG.EXE"), Executable);
        File.WriteAllText(InventoryPath,
            "start\tsize\tname\tout_of_scope\tranges\tlift\tlift_reason\n" + inventoryRows);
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

    public void WriteConfig(string sha256, string build = "BLD-TEST-1.0", object[]? input = null, string[]? spice86Arguments = null,
        string? recording = null, int casesPerFunction = 8, string? path = null) {
        var config = new {
            build,
            recording,
            casesPerFunction,
            input = input ?? [],
            spice86Arguments = spice86Arguments ?? [],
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
        File.WriteAllText(path ?? ConfigPath, JsonSerializer.Serialize(config));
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

    internal static byte[] BuildExecutable(byte[] program, (ushort Minimum, ushort Maximum)? extraParagraphs = null, ushort stackPointer = 0xFFFE) {
        byte[] code = new byte[Math.Max(0xA0, program.Length)];
        program.CopyTo(code, 0);
        int size = 0x20 + code.Length;
        byte[] image = new byte[size];
        using (BinaryWriter writer = new(new MemoryStream(image))) {
            writer.Write((byte)'M');
            writer.Write((byte)'Z');
            writer.Write((ushort)(size % 512)); // bytes on the last page
            writer.Write((ushort)((size + 511) / 512)); // pages
            writer.Write((ushort)0); // relocations
            writer.Write((ushort)2); // header paragraphs
            writer.Write(extraParagraphs?.Minimum ?? 0x1000); // minimum extra paragraphs: a 64 KiB segment for the stack
            writer.Write(extraParagraphs?.Maximum ?? 0xFFFF); // maximum extra paragraphs
            writer.Write((ushort)0); // SS
            writer.Write(stackPointer); // SP
            writer.Write((ushort)0); // checksum
            writer.Write((ushort)0); // IP
            writer.Write((ushort)0); // CS
            writer.Write((ushort)0x1C); // relocation table
        }
        code.CopyTo(image, 0x20);
        return image;
    }

    internal static void CopyDirectory(string from, string to) {
        Directory.CreateDirectory(to);
        foreach (string file in Directory.GetFiles(from)) {
            File.Copy(file, Path.Join(to, Path.GetFileName(file)));
        }
        foreach (string directory in Directory.GetDirectories(from)) {
            CopyDirectory(directory, Path.Join(to, Path.GetFileName(directory)));
        }
    }
}
