namespace RefurbishedDinosaurs.LiftChecker;

using System.Globalization;

using Spice86.Core.Emulator.InterruptHandlers.Dos.Ems;

/// <summary>
/// Compares the event logs of a case's two copies, with the rules of the generated-code checker
/// design (doc/generatedCodeChecker.md on kibertoad/Spice86#1, section 4.7) where they fit the protocol.
/// Every event other than a memory write is compared pairwise, in order. The memory writes between
/// two such events form a segment, and inside a segment each address must receive the same sequence
/// of bytes in both copies; the order of writes to different addresses is free. Nothing can observe
/// that order inside a segment: interrupt delivery is held, and each port access, interrupt, call and jump
/// starts a new segment. The interpreter and the generated code do write equal bytes in different
/// orders, as when a far return address is pushed offset first by one and segment first by the
/// other.
/// A difference in the frame region, the stack on the function's entry stack segment from the lowest
/// stack pointer either copy reached up to the one the function was entered with, is a note: the
/// function pops that memory before it returns, and only an interrupt handler could read it, which
/// overwrites it in the original as well. Memory below the lowest stack pointer is not stack: with
/// DS = SS it holds the data segment's globals, and writes there compare in full.
/// </summary>
internal sealed class Comparison {
    /// <summary>
    /// A push writes below SP before SP moves, and the last push of a copy may be followed by no
    /// event that sees the lower SP; the region reaches this many bytes below the lowest SP seen.
    /// </summary>
    public const int PushMargin = 8;

    private readonly uint _frameLow;
    private readonly uint _frameHigh;

    /// <param name="entry">The registers at the function's entry.</param>
    /// <param name="lowestStack">The lowest SP either copy reached on the entry stack segment.</param>
    public Comparison(Registers entry, int lowestStack) {
        uint segmentBase = (uint)entry.Ss * 16;
        int entrySp = (ushort)entry.Esp;
        _frameHigh = segmentBase + (uint)entrySp;
        _frameLow = segmentBase + (uint)Math.Max(0, Math.Min(lowestStack, entrySp) - PushMargin);
    }

    /// <summary>The first difference that makes the case disagree, or null.</summary>
    public string? Difference { get; private set; }

    /// <summary>Differences in the frame region.</summary>
    public List<string> Notes { get; } = [];

    public bool InFrame(uint address) => address >= _frameLow && address < _frameHigh;

    /// <summary>
    /// The two logs up to and including the last event other than a memory write that both hold, for
    /// copies whose logs were cut.
    /// </summary>
    public static (List<string> Original, List<string> Lifted) CommonKeptEvents(List<string> original, List<string> lifted) {
        int others = Math.Min(original.Count(IsOther), lifted.Count(IsOther));
        return (Through(original, others), Through(lifted, others));

        static bool IsOther(string text) => !text.StartsWith("W ", StringComparison.Ordinal);
        static List<string> Through(List<string> events, int others) {
            int end = 0;
            for (int index = 0; others > 0; index++) {
                if (IsOther(events[index])) {
                    others--;
                    end = index + 1;
                }
            }
            return events.GetRange(0, end);
        }
    }

    public void CompareEvents(List<string> original, List<string> lifted) {
        int originalIndex = 0;
        int liftedIndex = 0;
        for (int segment = 0; ; segment++) {
            List<(uint Address, byte Value)> originalWrites = Writes(original, ref originalIndex);
            List<(uint Address, byte Value)> liftedWrites = Writes(lifted, ref liftedIndex);
            string place = segment == 0 ? "before the first other event" : $"after '{original[originalIndex - originalWrites.Count - 1]}'";
            if (CompareWrites(originalWrites, liftedWrites, place) is { } writeDifference) {
                Difference = writeDifference;
                return;
            }
            bool originalEnded = originalIndex >= original.Count;
            bool liftedEnded = liftedIndex >= lifted.Count;
            if (originalEnded && liftedEnded) {
                return;
            }
            if (originalEnded || liftedEnded) {
                Difference = originalEnded
                    ? $"event {liftedIndex}: the lifted copy goes on with '{lifted[liftedIndex]}'"
                    : $"event {originalIndex}: the original goes on with '{original[originalIndex]}'";
                return;
            }
            if (original[originalIndex] != lifted[liftedIndex]) {
                Difference = $"event {originalIndex}: original '{original[originalIndex]}', lifted '{lifted[liftedIndex]}'";
                return;
            }
            originalIndex++;
            liftedIndex++;
        }
    }

    /// <summary>Compares the memory at the end, for copies whose writes went past the kept events.</summary>
    public void CompareMemory(byte[] original, byte[] lifted, bool frameOnlyAsNote) {
        int length = Math.Min(original.Length, lifted.Length);
        int frameDifferences = 0;
        for (int start = 0; start < length;) {
            int index = original.AsSpan(start, length - start).CommonPrefixLength(lifted.AsSpan(start, length - start));
            if (index == length - start) {
                break;
            }
            uint address = (uint)(start + index);
            if (!InFrame(address)) {
                Difference ??= $"memory at the end differs at {address:X5}: {original[address]:X2}/{lifted[address]:X2}";
                return;
            }
            frameDifferences++;
            start += index + 1;
        }
        if (frameDifferences > 0 && frameOnlyAsNote) {
            Notes.Add($"memory at the end differs in {frameDifferences} bytes of the frame region");
        }
    }

    /// <summary>
    /// Compares the EMS driver at the end, for copies whose writes went past the kept events: a page they
    /// wrote and then unmapped is not in the memory <see cref="CompareMemory"/> compares.
    /// </summary>
    public void CompareExpandedMemory(EmsState original, EmsState lifted) {
        // A state numbers its pages in the order the handles and the page map name them, so equal
        // allocations and maps give equal numbers.
        bool sameLayout = original.Pages.Length == lifted.Pages.Length
            && original.PageFrame.SequenceEqual(lifted.PageFrame)
            && original.SavedPageMap.SequenceEqual(lifted.SavedPageMap)
            && original.Handles.Length == lifted.Handles.Length
            && original.Handles.Zip(lifted.Handles).All(pair => pair.First.HandleNumber == pair.Second.HandleNumber
                && pair.First.Name == pair.Second.Name && pair.First.SavedPageMap == pair.Second.SavedPageMap
                && pair.First.LogicalPages.SequenceEqual(pair.Second.LogicalPages));
        if (!sameLayout) {
            Difference ??= "the EMS driver's handles or page map differ at the end";
            return;
        }
        for (int page = 0; page < original.Pages.Length; page++) {
            ReadOnlySpan<byte> a = original.Pages[page].Content.Span;
            ReadOnlySpan<byte> b = lifted.Pages[page].Content.Span;
            int offset = a.CommonPrefixLength(b);
            // The state leaves out the zeros at the end of a page, so equal beginnings can have other lengths.
            while (offset < Math.Max(a.Length, b.Length) && ByteAt(a, offset) == ByteAt(b, offset)) {
                offset++;
            }
            if (offset < Math.Max(a.Length, b.Length)) {
                EmmHandleState? owner = original.Handles.FirstOrDefault(handle => handle.LogicalPages.Contains(page));
                string name = owner is null ? "an EMS page of no handle" : $"page {owner.LogicalPages.IndexOf(page)} of EMS handle {owner.HandleNumber}";
                Difference ??= $"{name} differs at the end at {offset:X4}: {ByteAt(a, offset):X2}/{ByteAt(b, offset):X2}";
                return;
            }
        }

        static byte ByteAt(ReadOnlySpan<byte> content, int offset) => offset < content.Length ? content[offset] : (byte)0;
    }

    private static List<(uint Address, byte Value)> Writes(List<string> events, ref int index) {
        List<(uint, byte)> writes = [];
        while (index < events.Count && events[index].StartsWith("W ", StringComparison.Ordinal)) {
            string write = events[index];
            int equals = write.IndexOf('=', StringComparison.Ordinal);
            writes.Add((uint.Parse(write.AsSpan(2, equals - 2), NumberStyles.HexNumber, CultureInfo.InvariantCulture),
                byte.Parse(write.AsSpan(equals + 1), NumberStyles.HexNumber, CultureInfo.InvariantCulture)));
            index++;
        }
        return writes;
    }

    private string? CompareWrites(List<(uint Address, byte Value)> original, List<(uint Address, byte Value)> lifted, string place) {
        Dictionary<uint, List<byte>> originalByAddress = ByAddress(original);
        Dictionary<uint, List<byte>> liftedByAddress = ByAddress(lifted);
        IEnumerable<uint> addresses = original.Select(write => write.Address)
            .Concat(lifted.Select(write => write.Address))
            .Distinct();
        List<uint> frame = [];
        foreach (uint address in addresses) {
            List<byte> a = originalByAddress.GetValueOrDefault(address) ?? [];
            List<byte> b = liftedByAddress.GetValueOrDefault(address) ?? [];
            if (a.SequenceEqual(b)) {
                continue;
            }
            if (InFrame(address)) {
                frame.Add(address);
                continue;
            }
            return $"{place}: {address:X5} receives {Bytes(a)} in the original and {Bytes(b)} in the lifted copy";
        }
        if (frame.Count > 0) {
            frame.Sort();
            uint first = frame[0];
            Notes.Add($"{place}: the frame region differs at {frame.Count} bytes from {first:X5} " +
                $"({Bytes(originalByAddress.GetValueOrDefault(first) ?? [])} / {Bytes(liftedByAddress.GetValueOrDefault(first) ?? [])})");
        }
        return null;
    }

    private static Dictionary<uint, List<byte>> ByAddress(List<(uint Address, byte Value)> writes) {
        Dictionary<uint, List<byte>> result = [];
        foreach ((uint address, byte value) in writes) {
            if (!result.TryGetValue(address, out List<byte>? values)) {
                values = [];
                result[address] = values;
            }
            values.Add(value);
        }
        return result;
    }

    private static string Bytes(List<byte> values) =>
        values.Count == 0 ? "nothing" : string.Join(' ', values.Select(value => value.ToString("X2", CultureInfo.InvariantCulture)));
}
