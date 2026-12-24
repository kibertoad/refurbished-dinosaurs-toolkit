namespace RefurbishedDinosaurs.LiftChecker.Tests;

using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

/// <summary>
/// A synthetic game of three programs and a CD. MENU.EXE stops unless a CD drive is there and holds
/// DISC.TXT; otherwise it runs OTHER.EXE, PROG.EXE, OTHER.EXE and PROG.EXE again, each at the same
/// address, and waits. PROG.EXE is the program under check, <see cref="SyntheticProgram.Code"/> with an
/// exit in place of its last loop. OTHER.EXE has functions at an address inside one of PROG.EXE's functions
/// and at the address of one that PROG.EXE never runs.
/// </summary>
internal sealed class ChildProgram : IDisposable {
    private static readonly byte[] Menu = Assemble(
        [0x0E, 0x1F],                   // 00 push cs; pop ds
        [0xB4, 0x4A],                   // 02 mov ah,4Ah: give back the memory after the stack
        [0xBB, 0x20, 0x10],             // 04 mov bx,1020h
        [0xCD, 0x21],                   // 07 int 21h
        [0xB8, 0x00, 0x15],             // 09 mov ax,1500h: the number of CD drives
        [0x33, 0xDB],                   // 0C xor bx,bx
        [0xCD, 0x2F],                   // 0E int 2Fh
        [0x85, 0xDB],                   // 10 test bx,bx
        [0x74, 0x36],                   // 12 jz 004A
        [0xB8, 0x00, 0x3D],             // 14 mov ax,3D00h: open the CD's file
        [0xBA, 0x70, 0x00],             // 17 mov dx,0070
        [0xCD, 0x21],                   // 1A int 21h
        [0x72, 0x2C],                   // 1C jc 004A
        [0x8C, 0x0E, 0x64, 0x00],       // 1E mov [0064],cs: the segment of the command tail
        [0xBA, 0x80, 0x00],             // 22 mov dx,0080
        [0xE8, 0x18, 0x00],             // 25 call 0040
        [0xBA, 0x90, 0x00],             // 28 mov dx,0090
        [0xE8, 0x12, 0x00],             // 2B call 0040
        [0xBA, 0x80, 0x00],             // 2E mov dx,0080
        [0xE8, 0x0C, 0x00],             // 31 call 0040
        [0xBA, 0x90, 0x00],             // 34 mov dx,0090
        [0xE8, 0x06, 0x00],             // 37 call 0040
        [0xEB, 0xFE],                   // 3A jmp 003A
        [0x90, 0x90, 0x90, 0x90],       // 3C never run
        [0x0E, 0x07],                   // 40 push cs; pop es
        [0xBB, 0x60, 0x00],             // 42 mov bx,0060: the parameter block
        [0xB8, 0x00, 0x4B],             // 45 mov ax,4B00h: run the program at ds:dx
        [0xCD, 0x21],                   // 48 int 21h
        [0x0E, 0x1F],                   // 4A push cs; pop ds
        [0x85, 0xDB],                   // 4C test bx,bx: 0 only without a CD
        [0x74, 0x01],                   // 4E jz 0051
        [0xC3],                         // 50 ret
        [0xCD, 0x20]);                  // 51 int 20h

    private static readonly byte[] Other = Assemble(
        [0xE8, 0x14, 0x00],                   // 00 call 0017
        [0xE8, 0x20, 0x00],                   // 03 call 0026
        [0xCD, 0x20],                         // 06 int 20h
        new byte[0x17 - 0x08],
        [0x40, 0x40, 0xC3],                   // 17 inc ax; inc ax; ret, inside PROG.EXE's function at 14
        new byte[0x26 - 0x1A],
        [0x43, 0xC3]);                        // 26 inc bx; ret, at a function PROG.EXE never runs

    public ChildProgram(bool startsProgram = true) {
        byte[] menu = new byte[0xA0];
        Menu.CopyTo(menu, 0);
        menu[0x62] = 0x68; // the command tail at 0068: empty
        menu[0x69] = 0x0D;
        Encoding.ASCII.GetBytes("D:\\DISC.TXT\0").CopyTo(menu, 0x70);
        Encoding.ASCII.GetBytes("OTHER.EXE\0").CopyTo(menu, 0x80);
        Encoding.ASCII.GetBytes(startsProgram ? "PROG.EXE\0" : "OTHER.EXE\0").CopyTo(menu, 0x90);
        byte[] program = [.. SyntheticProgram.Code];
        program[0x12] = 0xCD; // int 20h in place of the loop
        program[0x13] = 0x20;
        MenuExe = SyntheticProgram.BuildExecutable(menu);
        ProgExe = SyntheticProgram.BuildExecutable(program);
        File.WriteAllBytes(Path.Join(Fixture.Installed, "MENU.EXE"), MenuExe);
        File.WriteAllBytes(Path.Join(Fixture.Installed, "PROG.EXE"), ProgExe);
        File.WriteAllBytes(Path.Join(Fixture.Installed, "OTHER.EXE"), SyntheticProgram.BuildExecutable(Other));
        File.WriteAllBytes(Image, BuildIso());
        // The program exits inside this one, so it never returns.
        File.AppendAllText(Fixture.InventoryPath, "1000:0000\t20\tmain\t\t\tnone\t\n");
        WriteConfig();
    }

    public SyntheticProgram Fixture { get; } = new();
    public string Image => Path.Join(Fixture.Root, "disc.iso");
    public byte[] MenuExe { get; }
    public byte[] ProgExe { get; }

    public void WriteConfig(string? cdDrive = "D", string? startSha256 = null, bool withStartSha256 = true, string checkedProgram = "PROG.EXE") {
        var config = new {
            build = "BLD-TEST-1.0",
            inventoryFile = "PROG.EXE",
            sha256 = Convert.ToHexStringLower(SHA256.HashData(ProgExe)),
            inventoryLoadSegment = "1000",
            startProgram = "MENU.EXE",
            startProgramSha256 = withStartSha256 ? startSha256 ?? Convert.ToHexStringLower(SHA256.HashData(MenuExe)) : null,
            checkedProgram,
            cdDrive,
            driveC = new { foldersFrom = "disc", installationTo = "." },
            instructionTimeScale = 1_000_000,
            stopAfterCycles = 2_000_000,
            cycleLimitPerCase = 100_000,
            cycleLimitPerCaseBasis = "a synthetic program whose function takes ten instructions",
        };
        File.WriteAllText(Fixture.ConfigPath, JsonSerializer.Serialize(config));
    }

    public (int Exit, string Output, string Error) Run(string command, params string[] extra) =>
        Fixture.Run(command, ["--cd", Image, .. extra]);

    public void Dispose() => Fixture.Dispose();

    private static byte[] Assemble(params byte[][] parts) => parts.SelectMany(part => part).ToArray();

    /// <summary>An ISO 9660 image with DISC.TXT in its root directory.</summary>
    private static byte[] BuildIso() {
        const int sector = 2048;
        byte[] image = new byte[20 * sector];
        Span<byte> volume = image.AsSpan(16 * sector, sector);
        volume[0] = 1;
        "CD001"u8.CopyTo(volume[1..]);
        volume[6] = 1;
        volume[8..72].Fill((byte)' ');
        "TEST"u8.CopyTo(volume[40..]);
        Both32(volume[80..], 20);
        Both16(volume[120..], 1);
        Both16(volume[124..], 1);
        Both16(volume[128..], sector);
        DirectoryRecord(volume[156..], 18, sector, 2, [0]);
        volume[881] = 1;
        Span<byte> end = image.AsSpan(17 * sector, sector);
        end[0] = 255;
        "CD001"u8.CopyTo(end[1..]);
        end[6] = 1;
        Span<byte> root = image.AsSpan(18 * sector, sector);
        int at = DirectoryRecord(root, 18, sector, 2, [0]);
        at += DirectoryRecord(root[at..], 18, sector, 2, [1]);
        DirectoryRecord(root[at..], 19, 4, 0, "DISC.TXT;1"u8);
        "disc"u8.CopyTo(image.AsSpan(19 * sector));
        return image;
    }

    private static int DirectoryRecord(Span<byte> to, int sector, int size, byte flags, ReadOnlySpan<byte> name) {
        int length = (33 + name.Length + 1) & ~1;
        to[0] = (byte)length;
        Both32(to[2..], sector);
        Both32(to[10..], size);
        to[18] = 95; // 1995-06-01
        to[19] = 6;
        to[20] = 1;
        to[25] = flags;
        Both16(to[28..], 1);
        to[32] = (byte)name.Length;
        name.CopyTo(to[33..]);
        return length;
    }

    private static void Both32(Span<byte> to, int value) {
        System.Buffers.Binary.BinaryPrimitives.WriteInt32LittleEndian(to, value);
        System.Buffers.Binary.BinaryPrimitives.WriteInt32BigEndian(to[4..], value);
    }

    private static void Both16(Span<byte> to, short value) {
        System.Buffers.Binary.BinaryPrimitives.WriteInt16LittleEndian(to, value);
        System.Buffers.Binary.BinaryPrimitives.WriteInt16BigEndian(to[2..], value);
    }
}
