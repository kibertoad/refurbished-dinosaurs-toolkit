namespace RefurbishedDinosaurs.LiftChecker.Tests;

using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

/// <summary>
/// A synthetic game of three programs and a CD. MENU.EXE stops unless a CD drive is there and holds
/// DISC.TXT; otherwise it runs OTHER.EXE, PROG.EXE, OTHER.EXE and PROG.EXE again, each at the same
/// address, and waits. PROG.EXE is the program under check, <see cref="SyntheticProgram.Code"/> with an
/// exit in place of its last loop. OTHER.EXE has functions at an address inside one of PROG.EXE's functions,
/// at the address of one that PROG.EXE never runs, at the address of one that PROG.EXE runs, there
/// under another segment, and at the address of one that jumps, whose jump leads into the middle of it.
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

    private static byte[] Other(bool sameFirstInstruction) => Assemble(
        [0xE8, 0x14, 0x00],                   // 00 call 0017
        [0xE8, 0x20, 0x00],                   // 03 call 0026
        [0xEB, 0x28],                         // 06 jmp 0030
        new byte[0x12 - 0x08],
        [0x90, 0x90],                         // 12 nop; nop, then on into 14
        [0xCB],                               // 14 retf, at PROG.EXE's function at 14
        new byte[0x17 - 0x15],
        [0x40, 0x40, 0xC3],                   // 17 inc ax; inc ax; ret, inside PROG.EXE's function at 14
        new byte[0x26 - 0x1A],
        [0x43, 0xC3],                         // 26 inc bx; ret, at a function PROG.EXE never runs
        new byte[0x2A - 0x28],
        sameFirstInstruction                  // 2A at PROG.EXE's function at 2A, which jumps to 14
            ? [0xB4, 0x30, 0xEB, 0xE4]        //    mov ah,30h, as in PROG.EXE; jmp 0012
            : [0xEB, 0xE6, 0x90, 0x90],       //    jmp 0012
        new byte[0x30 - 0x2E],
        [0x8C, 0xC8, 0x40],                   // 30 mov ax,cs; inc ax
        [0x2E, 0xA3, 0x82, 0x00],             // 33 mov cs:[0082],ax
        [0x2E, 0xFF, 0x1E, 0x80, 0x00],       // 37 call far cs:[0080], the segment after this one at 0004
        [0x0E],                               // 3C push cs
        [0xE8, 0xEA, 0xFF],                   // 3D call 002A, which returns with retf
        [0xCD, 0x20],                         // 40 int 20h
        new byte[0x80 - 0x42],
        [0x04, 0x00, 0x00, 0x00]);            // 80 the far pointer, whose segment 09 fills in

    /// <summary>
    /// An OTHER.EXE with one function, at the address where PROG.EXE's function at 2A goes on after its call:
    /// under PROG.EXE's segment and offset, or under the segment after it.
    /// </summary>
    public static byte[] OtherWithAFunctionAfterACall(bool sameSegment) => Assemble(
        [0x8C, 0xC8, 0x40],                   // 00 mov ax,cs; inc ax
        [0x2E, 0xA3, 0x82, 0x00],             // 03 mov cs:[0082],ax
        sameSegment
            ? [0xE8, 0x2A, 0x00, 0x90, 0x90]  // 07 call 0034; nop; nop
            : [0x2E, 0xFF, 0x1E, 0x80, 0x00], // 07 call far cs:[0080], the segment after this one at 0024
        [0xCD, 0x20],                         // 0C int 20h
        new byte[0x34 - 0x0E],
        [0x43, (byte)(sameSegment ? 0xC3 : 0xCB)], // 34 inc bx; ret or retf
        new byte[0x80 - 0x36],
        [0x24, 0x00, 0x00, 0x00]);            // 80 the far pointer, whose segment 03 fills in

    /// <summary>
    /// A program whose header asks for no extra memory, so DOS loads it at the end of the memory block
    /// and nothing over the start of it, where PROG.EXE was. It then puts a RETF at the address of the
    /// function that PROG.EXE never runs and calls it.
    /// </summary>
    private static readonly byte[] High = Assemble(
        [0xC6, 0x06, 0x26, 0x01, 0xCB],       // 00 mov byte [0126],CBh: ds is the PSP
        [0x8C, 0xD8],                         // 05 mov ax,ds
        [0x05, 0x10, 0x00],                   // 07 add ax,10h
        [0x0E],                               // 0A push cs
        [0xB9, 0x17, 0x00],                   // 0B mov cx,0017
        [0x51, 0x50],                         // 0E push cx; push ax
        [0xB9, 0x26, 0x00],                   // 10 mov cx,0026
        [0x51, 0xCB],                         // 13 push cx; retf
        [0x90, 0x90],                         // 15 never run
        [0xCD, 0x20]);                        // 17 int 20h

    /// <summary>
    /// A program that keeps only its first 100h bytes, runs BIG.EXE over the rest, and puts back the code
    /// of its two functions there. It calls the one at 0800 before and after, and the one at 0900 only after.
    /// </summary>
    private static readonly byte[] Swap = Assemble(
        [0x0E, 0x1F],                         // 00 push cs; pop ds
        [0xB8, 0x05, 0x00],                   // 02 mov ax,5
        [0xE8, 0xF8, 0x07],                   // 05 call 0800
        [0xBB, 0x20, 0x00],                   // 08 mov bx,20h: the PSP and the first 100h bytes
        [0xB4, 0x4A],                         // 0B mov ah,4Ah
        [0xCD, 0x21],                         // 0D int 21h
        [0x0E, 0x07],                         // 0F push cs; pop es
        [0x8C, 0x0E, 0x64, 0x00],             // 11 mov [0064],cs: the segment of the command tail
        [0xBB, 0x60, 0x00],                   // 15 mov bx,0060: the parameter block
        [0xBA, 0x70, 0x00],                   // 18 mov dx,0070
        [0xB8, 0x00, 0x4B],                   // 1B mov ax,4B00h
        [0xCD, 0x21],                         // 1E int 21h
        [0x0E, 0x1F],                         // 20 push cs; pop ds
        [0xC7, 0x06, 0x00, 0x08, 0x40, 0xC3], // 22 mov word [0800],C340h
        [0xC7, 0x06, 0x00, 0x09, 0x43, 0xC3], // 28 mov word [0900],C343h
        [0xB8, 0x06, 0x00],                   // 2E mov ax,6
        [0xE8, 0xCC, 0x07],                   // 31 call 0800
        [0xE8, 0xC9, 0x08],                   // 34 call 0900
        [0xCD, 0x20],                         // 37 int 20h
        new byte[0x62 - 0x39],
        [0x68, 0x00, 0x00, 0x00],             // 62 the command tail at 0068
        new byte[0x69 - 0x66],
        [0x0D],                               // 69 its end
        new byte[0x70 - 0x6A],
        "BIG.EXE\0"u8.ToArray(),              // 70
        new byte[0x800 - 0x78],
        [0x40, 0xC3],                         // 800 inc ax; ret
        new byte[0x900 - 0x802],
        [0x43, 0xC3]);                        // 900 inc bx; ret

    /// <summary>A program that reads and clears MSCDEX's media-changed flag in a recorded function.</summary>
    public void UseCdMediaChangeProgram() {
        byte[] code = Assemble(
            [0x0E, 0x07],                         // 00 push cs; pop es
            [0x26, 0x8C, 0x06, 0x30, 0x00],       // 02 mov es:[0030],es: the request's buffer segment
            [0xE8, 0x06, 0x00],                   // 07 call 0010
            [0xCD, 0x20],                         // 0A int 20h
            new byte[0x10 - 0x0C],
            [0xBB, 0x20, 0x00],                   // 10 mov bx,0020h: request packet at es:bx
            [0xB8, 0x10, 0x15, 0xCD, 0x2F],       // 13 mov ax,1510h; int 2Fh: send device request
            [0x26, 0xA0, 0x41, 0x00, 0xC3],       // 18 mov al,es:[0041]; ret
            new byte[0x20 - 0x1D],
            [0x1A, 0x00, 0x03],                   // 20 packet length, drive subunit 0, IOCTL input
            new byte[0x2E - 0x23],
            [0x40, 0x00, 0x00, 0x00, 0x02, 0x00], // 2E buffer pointer and length
            new byte[0x40 - 0x34],
            [0x09, 0x00]);                        // 40 media-changed control code and result byte
        File.WriteAllBytes(Path.Join(Fixture.Installed, "PROG.EXE"), SyntheticProgram.BuildExecutable(code));
        File.AppendAllText(Fixture.InventoryPath, "1000:0010\t13\tread_media_change\t\t\tnone\t\n");
        WriteConfig(startProgram: "PROG.EXE");
    }

    /// <param name="startsProgram">Whether the menu starts PROG.EXE at all.</param>
    /// <param name="sameFirstInstruction">
    /// Whether the two programs' functions at 2A start with the same instruction. The generator then has one
    /// method for both, and otherwise one for each.
    /// </param>
    /// <param name="other">The code of OTHER.EXE, in place of the one above.</param>
    public ChildProgram(bool startsProgram = true, bool sameFirstInstruction = false, byte[]? other = null) {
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
        File.WriteAllBytes(Path.Join(Fixture.Installed, "MENU.EXE"), SyntheticProgram.BuildExecutable(menu));
        File.WriteAllBytes(Path.Join(Fixture.Installed, "PROG.EXE"), SyntheticProgram.BuildExecutable(program));
        File.WriteAllBytes(Path.Join(Fixture.Installed, "OTHER.EXE"), SyntheticProgram.BuildExecutable(other ?? Other(sameFirstInstruction)));
        File.WriteAllBytes(Path.Join(Fixture.Installed, "HIGH.EXE"), SyntheticProgram.BuildExecutable(High, extraParagraphs: (0, 0), stackPointer: 0xA0));
        File.WriteAllBytes(Path.Join(Fixture.Installed, "SWAP.EXE"), SyntheticProgram.BuildExecutable(Swap, stackPointer: 0x100));
        byte[] big = new byte[0x1000];
        big[0] = 0xCD; // int 20h
        big[1] = 0x20;
        File.WriteAllBytes(Path.Join(Fixture.Installed, "BIG.EXE"), SyntheticProgram.BuildExecutable(big));
        File.WriteAllBytes(Image, BuildIso());
        // The program exits inside this one, so it never returns.
        File.AppendAllText(Fixture.InventoryPath, "1000:0000\t20\tmain\t\t\tnone\t\n");
        // PROG.EXE only runs on into this one from the function at 14.
        File.AppendAllText(Fixture.InventoryPath, "1000:0017\t15\tran_into\t\t\tnone\t\n");
        WriteConfig();
    }

    public SyntheticProgram Fixture { get; } = new();
    public string Image => Path.Join(Fixture.Root, "disc.iso");

    public void WriteConfig(string? cdDrive = "D", string? startSha256 = null, bool withStartSha256 = true, string checkedProgram = "PROG.EXE", string startProgram = "MENU.EXE") {
        string Sha256(string program) => Convert.ToHexStringLower(SHA256.HashData(File.ReadAllBytes(Path.Join(Fixture.Installed, program))));
        var config = new {
            build = "BLD-TEST-1.0",
            inventoryFile = "PROG.EXE",
            sha256 = Sha256(checkedProgram),
            inventoryLoadSegment = "1000",
            startProgram,
            startProgramSha256 = withStartSha256 ? startSha256 ?? Sha256(startProgram) : null,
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
