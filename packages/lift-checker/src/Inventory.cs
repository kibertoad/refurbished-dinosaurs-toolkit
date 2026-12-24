namespace RefurbishedDinosaurs.LiftChecker;

using System.Globalization;

/// <summary>One row of a function inventory.</summary>
internal sealed class InventoryRow {
    public required string[] Columns { get; init; }

    public string Start => Columns[0];
    public int Size => int.Parse(Columns[1], CultureInfo.InvariantCulture);
    public string Ranges => Columns[4];

    public string Lift {
        get => Columns[5];
        set => Columns[5] = value;
    }

    public string LiftReason {
        get => Columns[6];
        set => Columns[6] = value;
    }

    /// <summary>The start as segment and offset in the inventory's notation.</summary>
    public (ushort Segment, ushort Offset) StartAddress => Inventory.ParseAddress(Start);

    /// <summary>
    /// The half-open body ranges in the inventory's notation, as segment, start offset and end offset.
    /// The end is an int so that a body ending at the end of its segment ends at 0x10000, not 0.
    /// </summary>
    public IReadOnlyList<(ushort Segment, ushort Start, int End)> BodyRanges {
        get {
            if (string.IsNullOrEmpty(Ranges)) {
                (ushort segment, ushort offset) = StartAddress;
                return [(segment, offset, offset + Size)];
            }
            List<(ushort, ushort, int)> result = [];
            foreach (string pair in Ranges.Split(' ', StringSplitOptions.RemoveEmptyEntries)) {
                string[] ends = pair.Split("..");
                (ushort segment, ushort start) = Inventory.ParseAddress(ends[0]);
                (ushort endSegment, ushort end) = Inventory.ParseAddress(ends[1]);
                if (endSegment != segment) {
                    throw new InvalidDataException($"range {pair} crosses segments");
                }
                // A range that ends at the end of its segment is written with the end offset 0000.
                result.Add((segment, start, end == 0 ? 0x10000 : end));
            }
            return result;
        }
    }
}

/// <summary>A function inventory TSV with its seven columns.</summary>
internal sealed class Inventory {
    public const string Header = "start\tsize\tname\tout_of_scope\tranges\tlift\tlift_reason";

    public required string Path { get; init; }
    public required List<InventoryRow> Rows { get; init; }

    public static Inventory Load(string path) {
        string[] lines = File.ReadAllLines(path);
        if (lines.Length == 0 || lines[0] != Header) {
            throw new InvalidDataException($"{path} does not start with the seven-column header");
        }
        List<InventoryRow> rows = [];
        foreach (string line in lines.Skip(1)) {
            if (line.Length == 0) {
                continue;
            }
            string[] columns = line.Split('\t');
            if (columns.Length != 7) {
                throw new InvalidDataException($"{path}: row '{line}' does not have seven columns");
            }
            rows.Add(new InventoryRow { Columns = columns });
        }
        return new Inventory { Path = path, Rows = rows };
    }

    public void Save() {
        IEnumerable<string> lines = Rows.Select(row => string.Join('\t', row.Columns));
        string text = Header + "\n" + string.Join("\n", lines) + "\n";
        string temporary = Path + ".tmp";
        File.WriteAllText(temporary, text);
        File.Move(temporary, Path, overwrite: true);
    }

    public static (ushort Segment, ushort Offset) ParseAddress(string text) {
        string[] parts = text.Split(':');
        if (parts.Length != 2) {
            throw new InvalidDataException($"'{text}' is not SSSS:OOOO");
        }
        return (Convert.ToUInt16(parts[0], 16), Convert.ToUInt16(parts[1], 16));
    }

    /// <summary>The directory name a function's cases go under: the start with '_' for ':'.</summary>
    public static string Key(string start) => start.Replace(':', '_');
}

/// <summary>
/// Translates between the inventory's MZ notation (the image loaded at the inventory's segment) and
/// the addresses Spice86 runs the image at. The load segment comes from the run: the CS the program
/// starts with less the initial CS in the MZ header.
/// </summary>
internal sealed class AddressMap {
    public AddressMap(ushort inventorySegment, ushort loadSegment) {
        InventorySegment = inventorySegment;
        LoadSegment = loadSegment;
    }

    public ushort InventorySegment { get; }
    public ushort LoadSegment { get; }

    public (ushort Segment, ushort Offset) ToRun(ushort segment, ushort offset) =>
        ((ushort)(segment - InventorySegment + LoadSegment), offset);

    public (ushort Segment, ushort Offset) ToInventory(ushort segment, ushort offset) =>
        ((ushort)(segment - LoadSegment + InventorySegment), offset);

    public uint ToRunLinear(ushort segment, ushort offset) {
        (ushort runSegment, ushort runOffset) = ToRun(segment, offset);
        return (uint)(runSegment * 16 + runOffset);
    }

    /// <summary>The inventory-notation linear address of a run address, or null when it lies below the image.</summary>
    public long ToInventoryLinear(ushort segment, ushort offset) =>
        (long)segment * 16 + offset - LoadSegment * 16L + InventorySegment * 16L;

    /// <summary>Whether the file starts with a whole MZ header.</summary>
    public static bool IsExecutable(byte[] image) => image.Length >= 0x1C && image[0] == 'M' && image[1] == 'Z';

    /// <summary>Reads the initial CS from an MZ header.</summary>
    public static ushort ReadInitialCs(byte[] image) {
        if (!IsExecutable(image)) {
            throw new InvalidDataException("not an MZ executable");
        }
        return BitConverter.ToUInt16(image, 0x16);
    }
}
