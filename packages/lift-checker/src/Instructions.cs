namespace RefurbishedDinosaurs.LiftChecker;

using Spice86.Core.Emulator.CPU;
using Spice86.Core.Emulator.CPU.CfgCpu.ParsedInstruction;
using Spice86.Core.Emulator.CPU.CfgCpu.Parser;
using Spice86.Core.Emulator.Memory;
using Spice86.Shared.Emulator.Memory;
using Spice86.Shared.Utils;

/// <summary>The kinds of instruction the checker tells apart.</summary>
internal enum InstructionClass {
    Other,
    ConditionalBranch,
    IndirectJump,
    Call,
    Interrupt,
}

/// <summary>Classifies x86 instructions by their opcode bytes, and finds their lengths with Spice86's parser.</summary>
internal sealed class Instructions {
    private readonly IMemory _memory;
    private readonly InstructionParser _parser;
    private readonly State _state;

    public Instructions(IMemory memory, State state) {
        _memory = memory;
        _state = state;
        _parser = new InstructionParser(memory, state, new SequentialIdAllocator());
    }

    public int Length(ushort segment, ushort offset) {
        CfgInstruction instruction = _parser.ParseInstructionAt(new SegmentedAddress(segment, offset));
        return instruction.Length;
    }

    /// <summary>
    /// The class of the instruction at an address, and for INT its vector. INTO is an interrupt when
    /// the overflow flag is set, which makes the CPU take it.
    /// </summary>
    public (InstructionClass Class, byte Vector) Classify(ushort segment, ushort offset) {
        uint address = (uint)(segment * 16 + offset);
        int index = 0;
        byte opcode = _memory.SneakilyRead(address);
        while (IsPrefix(opcode) && index < 14) {
            index++;
            opcode = _memory.SneakilyRead((uint)(segment * 16 + (ushort)(offset + index)));
        }
        byte next = _memory.SneakilyRead((uint)(segment * 16 + (ushort)(offset + index + 1)));
        int reg = (next >> 3) & 7;
        return opcode switch {
            >= 0x70 and <= 0x7F => (InstructionClass.ConditionalBranch, 0),
            >= 0xE0 and <= 0xE3 => (InstructionClass.ConditionalBranch, 0),
            0x0F when next is >= 0x80 and <= 0x8F => (InstructionClass.ConditionalBranch, 0),
            0xE8 or 0x9A => (InstructionClass.Call, 0),
            0xFF when reg is 2 or 3 => (InstructionClass.Call, 0),
            0xFF when reg is 4 or 5 => (InstructionClass.IndirectJump, 0),
            0xCD => (InstructionClass.Interrupt, next),
            0xCC => (InstructionClass.Interrupt, 3),
            0xCE when _state.OverflowFlag => (InstructionClass.Interrupt, 4),
            _ => (InstructionClass.Other, 0),
        };
    }

    private static bool IsPrefix(byte value) =>
        value is 0x26 or 0x2E or 0x36 or 0x3E or 0x64 or 0x65 or 0x66 or 0x67 or 0xF0 or 0xF2 or 0xF3;
}

/// <summary>The conditional branches and indirect jumps in a function's body, found by decoding it from its start.</summary>
internal sealed class BranchMap {
    public required List<ushort> ConditionalBranches { get; init; }
    public required List<ushort> IndirectJumps { get; init; }

    /// <summary>A range the decoder could not walk to its end, or null.</summary>
    public string? DecodeProblem { get; init; }

    /// <summary>Every branch outcome: each conditional branch taken and not taken.</summary>
    public IEnumerable<(ushort Offset, bool Taken)> Outcomes =>
        ConditionalBranches.SelectMany(offset => new[] { (offset, true), (offset, false) });

    public static BranchMap Decode(Instructions instructions, IEnumerable<(ushort Segment, ushort Start, int End)> runRanges) {
        List<ushort> branches = [];
        List<ushort> indirect = [];
        string? problem = null;
        foreach ((ushort segment, ushort start, int end) in runRanges) {
            int offset = start;
            while (offset < end) {
                int length;
                try {
                    length = instructions.Length(segment, (ushort)offset);
                } catch (Exception exception) when (exception is not OutOfMemoryException) {
                    problem = $"{segment:X4}:{offset:X4} does not decode ({exception.GetType().Name})";
                    break;
                }
                if (length <= 0) {
                    problem = $"{segment:X4}:{offset:X4} decodes to length {length}";
                    break;
                }
                (InstructionClass kind, _) = instructions.Classify(segment, (ushort)offset);
                if (kind == InstructionClass.ConditionalBranch) {
                    branches.Add((ushort)offset);
                } else if (kind == InstructionClass.IndirectJump) {
                    indirect.Add((ushort)offset);
                }
                offset += length;
            }
            if (offset > end && problem is null) {
                problem = $"the last instruction before {segment:X4}:{end:X4} runs past the range";
            }
        }
        return new BranchMap { ConditionalBranches = branches, IndirectJumps = indirect, DecodeProblem = problem };
    }
}
