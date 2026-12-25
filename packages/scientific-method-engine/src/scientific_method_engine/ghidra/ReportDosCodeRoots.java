// Prints the DOS exits and interrupt handlers a real-mode program's code names, and its unresolved indirect calls and jumps.
// @category Restoration

import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Deque;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeMap;

import ghidra.app.script.GhidraScript;
import ghidra.program.model.address.Address;
import ghidra.program.model.address.AddressSpace;
import ghidra.program.model.address.ProtectedAddressSpace;
import ghidra.program.model.address.SegmentedAddress;
import ghidra.program.model.address.SegmentedAddressSpace;
import ghidra.program.model.lang.Register;
import ghidra.program.model.listing.Function;
import ghidra.program.model.listing.Instruction;
import ghidra.program.model.listing.InstructionIterator;
import ghidra.program.model.scalar.Scalar;
import ghidra.program.model.symbol.Reference;

public class ReportDosCodeRoots extends GhidraScript {
    private static final int LOOK_BACK = 12;
    private static final int MAX_LINES = 1000;
    private final Map<Address, String> exits = new TreeMap<>();
    private final Map<Address, String> handlers = new TreeMap<>();
    private final List<String> open = new ArrayList<>();
    private int printed;
    private int suppressed;

    @Override
    protected void run() throws Exception {
        if (getScriptArgs().length != 0) {
            throw new IllegalArgumentException("ReportDosCodeRoots takes no arguments.");
        }
        // Ghidra's protected-mode space, which an NE program gets, extends the real-mode one.
        AddressSpace space = currentProgram.getAddressFactory().getDefaultAddressSpace();
        if (!(space instanceof SegmentedAddressSpace) || space instanceof ProtectedAddressSpace) {
            throw new IllegalArgumentException("ReportDosCodeRoots reads a real-mode program with segmented addresses.");
        }
        if (getFirstInstruction() == null) {
            throw new IllegalStateException("The program has no decoded instructions. Analyse it first.");
        }
        List<Instruction> vectors = new ArrayList<>();
        InstructionIterator instructions = currentProgram.getListing().getInstructions(true);
        while (instructions.hasNext()) {
            if (monitor.isCancelled()) {
                throw new InterruptedException("Code root report cancelled.");
            }
            Instruction instruction = instructions.next();
            Address at = instruction.getAddress();
            int interrupt = interrupt(instruction);
            if (interrupt == 0x20 || interrupt == 0x27) {
                exit(instruction, String.format("INT %02Xh ends the program", interrupt));
            } else if (interrupt == 0x21) {
                Integer service = value(instruction, "AH");
                if (service == null) {
                    open.add("service " + at + ": AH is not shown to be a constant here");
                } else if (service == 0x4C || service == 0x31 || service == 0) {
                    exit(instruction, String.format("INT 21h function %02Xh ends the program", service));
                } else if (service == 0x25) {
                    vectors.add(instruction);
                }
            } else if (interrupt < 0 && isIndirect(instruction)) {
                indirect(instruction, getFunctionContaining(at));
            }
        }
        // Read once every exit is known, since what follows an exit says nothing about CS.
        Set<Integer> uncertain = uncertainSegments();
        for (Instruction each : vectors) {
            vector(uncertain, each);
        }
        for (Map.Entry<Address, String> exit : exits.entrySet()) {
            line("root: exit\t" + exit.getKey() + "\t" + exit.getValue());
        }
        for (Map.Entry<Address, String> handler : handlers.entrySet()) {
            line("root: function\t" + handler.getKey() + "\t" + handler.getValue());
        }
        for (String each : open) {
            line(each);
        }
        if (suppressed > 0) {
            println("Stopped printing at " + MAX_LINES + " lines; " + suppressed + " more are not shown.");
        }
        println("Found " + (exits.size() + handlers.size()) + " roots to apply and "
            + open.size() + " places to read by hand.");
    }

    private void line(String text) {
        if (printed < MAX_LINES) {
            println(text);
            printed++;
        } else {
            suppressed++;
        }
    }

    private void exit(Instruction instruction, String reason) {
        if (instruction.hasFallthrough()) {
            exits.put(instruction.getAddress(), reason);
        }
    }

    /**
     * The segments that some code reaches with another CS than the segment Ghidra shows. Ghidra starts a segment
     * at each paragraph a relocation names, so such a paragraph can lie inside a larger code segment, where an
     * offset counts from that segment's start. A near transfer keeps CS, and a far one names it. What Ghidra
     * decoded past an exit is left out, since it can be data.
     */
    private Set<Integer> uncertainSegments() throws Exception {
        Set<Integer> uncertain = new HashSet<>();
        Set<Address> pastExits = pastExits();
        InstructionIterator instructions = currentProgram.getListing().getInstructions(true);
        while (instructions.hasNext()) {
            if (monitor.isCancelled()) {
                throw new InterruptedException("Code root report cancelled.");
            }
            Instruction instruction = instructions.next();
            // An overlay block's addresses have no segment.
            if (!(instruction.getAddress() instanceof SegmentedAddress)
                || exits.containsKey(instruction.getAddress()) || pastExits.contains(instruction.getAddress())) {
                continue;
            }
            int own = segment(instruction.getAddress());
            Instruction next = instruction.hasFallthrough() ? getInstructionAt(instruction.getFallThrough()) : null;
            if (next != null && next.getAddress() instanceof SegmentedAddress) {
                near(uncertain, own, next.getAddress());
            }
            byte[] code = instruction.getBytes();
            boolean far = instruction.getMnemonicString().endsWith("F");
            for (Reference reference : instruction.getReferencesFrom()) {
                Address target = reference.getToAddress();
                if (!reference.getReferenceType().isCall() && !reference.getReferenceType().isJump()
                    || !(target instanceof SegmentedAddress)) {
                    continue;
                }
                if (!far) {
                    near(uncertain, own, target);
                } else if (code.length == 5 && (code[0] == (byte) 0x9A || code[0] == (byte) 0xEA)
                    && segment(target) != ((code[3] & 0xFF) | (code[4] & 0xFF) << 8)) {
                    uncertain.add(segment(target));
                }
            }
        }
        return uncertain;
    }

    /** The instructions that running past an exit leads to, up to the start of any function. */
    private Set<Address> pastExits() throws Exception {
        Set<Address> past = new HashSet<>();
        Deque<Address> pending = new ArrayDeque<>();
        for (Address exit : exits.keySet()) {
            pending.add(getInstructionAt(exit).getFallThrough());
        }
        while (!pending.isEmpty()) {
            monitor.checkCancelled();
            Address at = pending.remove();
            Instruction instruction = getInstructionAt(at);
            if (instruction == null || getFunctionAt(at) != null || !past.add(at)) {
                continue;
            }
            if (instruction.hasFallthrough()) {
                pending.add(instruction.getFallThrough());
            }
            for (Reference reference : instruction.getReferencesFrom()) {
                if (reference.getReferenceType().isJump()) {
                    pending.add(reference.getToAddress());
                }
            }
        }
        return past;
    }

    private static void near(Set<Integer> uncertain, int own, Address target) {
        if (segment(target) != own) {
            uncertain.add(own);
            uncertain.add(segment(target));
        }
    }

    private static int segment(Address address) {
        return ((SegmentedAddress) address).getSegment();
    }

    /** DS:DX of function 25h. The handler is in the code's own segment only when DS was last loaded from CS. */
    private void vector(Set<Integer> uncertain, Instruction instruction) {
        Address at = instruction.getAddress();
        Integer vector = value(instruction, "AL");
        Integer offset = value(instruction, "DX");
        String name = vector == null ? "an interrupt" : String.format("interrupt %02Xh", vector);
        if (offset == null) {
            open.add("vector " + at + ": sets " + name + " to an address that is not shown to be a constant here");
            return;
        }
        if (!(at instanceof SegmentedAddress)) {
            open.add(String.format("vector %s: sets %s to DS:%04X in code whose segment is not known", at, name,
                offset));
            return;
        }
        int segment = segment(at);
        if (!dataSegmentIsCode(instruction)) {
            open.add(String.format("vector %s: sets %s to DS:%04X, and DS is not shown to be %04X here", at, name,
                offset, segment));
            return;
        }
        if (uncertain.contains(segment)) {
            open.add(String.format("vector %s: sets %s to CS:%04X, and CS is not shown to be %04X here", at, name,
                offset, segment));
            return;
        }
        Address handler = ((SegmentedAddressSpace) at.getAddressSpace()).getAddress(segment, offset);
        if (!currentProgram.getMemory().getLoadedAndInitializedAddressSet().contains(handler)) {
            open.add("vector " + at + ": sets " + name + " to " + handler + ", outside the program");
        } else if (getFunctionAt(handler) == null) {
            // Several places can install one handler, which gets one row.
            handlers.putIfAbsent(handler, "handler of " + name + ", set at " + at);
        }
    }

    /** The interrupt an INT instruction calls, or -1. */
    private int interrupt(Instruction instruction) {
        if (!instruction.getMnemonicString().equals("INT")) {
            return -1;
        }
        Scalar number = instruction.getScalar(0);
        return number == null ? -1 : (int) number.getUnsignedValue();
    }

    private static boolean isIndirect(Instruction instruction) {
        return instruction.getFlowType().isComputed()
            && (instruction.getFlowType().isCall() || instruction.getFlowType().isJump())
            && !instruction.getMnemonicString().startsWith("INT");
    }

    /**
     * Lists an indirect call or jump that has no known target, and a jump that is in no function or has a target in
     * none. When a target lies before its function's start or past the next function, Ghidra can make it a function
     * of its own and drop the other targets from the body of the function with the jump.
     */
    private void indirect(Instruction instruction, Function function) {
        boolean resolved = false;
        List<String> outside = new ArrayList<>();
        for (Reference reference : instruction.getReferencesFrom()) {
            if (reference.getReferenceType().isFlow()) {
                resolved = true;
                Address target = reference.getToAddress();
                if (getInstructionAt(target) != null && getFunctionContaining(target) == null) {
                    outside.add(target.toString());
                }
            }
        }
        if (resolved && (!instruction.getFlowType().isJump() || function != null && outside.isEmpty())) {
            return;
        }
        open.add("indirect " + instruction.getAddress() + ": " + instruction + " in "
            + (function == null ? "no function" : function.getEntryPoint())
            + (outside.isEmpty() ? "" : ", with targets in no function: " + String.join(" ", outside)));
    }

    /**
     * The constant a register holds before an instruction, or null. It reads back over the instructions that
     * fall through to it, and stops at a function's start, a jump or call target, a call and any other write.
     */
    private Integer value(Instruction instruction, String name) {
        Register wanted = currentProgram.getRegister(name);
        Instruction later = instruction;
        for (int i = 0; i < LOOK_BACK; i++) {
            Instruction earlier = previous(later);
            if (earlier == null) {
                return null;
            }
            for (Object result : earlier.getResultObjects()) {
                if (!(result instanceof Register) || !overlaps((Register) result, wanted)) {
                    continue;
                }
                Register written = earlier.getRegister(0);
                if (written == null || !overlaps(written, wanted) || written.getBitLength() < wanted.getBitLength()) {
                    return null;
                }
                long whole;
                if (earlier.getMnemonicString().equals("MOV") && earlier.getScalar(1) != null) {
                    whole = earlier.getScalar(1).getUnsignedValue();
                } else if (earlier.getMnemonicString().equals("XOR") && written.equals(earlier.getRegister(1))) {
                    whole = 0;
                } else {
                    return null;
                }
                int shift = wanted.getLeastSignificantBitInBaseRegister() - written.getLeastSignificantBitInBaseRegister();
                return (int) (whole >>> shift & (1L << wanted.getBitLength()) - 1);
            }
            later = earlier;
        }
        return null;
    }

    private boolean dataSegmentIsCode(Instruction instruction) {
        Instruction later = instruction;
        for (int i = 0; i < LOOK_BACK; i++) {
            Instruction earlier = previous(later);
            if (earlier == null) {
                return false;
            }
            for (Object result : earlier.getResultObjects()) {
                if (result instanceof Register && ((Register) result).getName().equals("DS")) {
                    Instruction source = previous(earlier);
                    if (source == null) {
                        return false;
                    }
                    if (earlier.getMnemonicString().equals("POP")) {
                        return source.toString().equals("PUSH CS");
                    }
                    Register from = earlier.getRegister(1);
                    return earlier.getMnemonicString().equals("MOV") && from != null
                        && source.toString().equals("MOV " + from.getName() + ",CS");
                }
            }
            later = earlier;
        }
        return false;
    }

    private static boolean overlaps(Register one, Register other) {
        if (!one.getBaseRegister().equals(other.getBaseRegister())) {
            return false;
        }
        int start = one.getLeastSignificantBitInBaseRegister();
        int otherStart = other.getLeastSignificantBitInBaseRegister();
        return start < otherStart + other.getBitLength() && otherStart < start + one.getBitLength();
    }

    /** The instruction that falls through to this one and is the only way to it, or null. */
    private Instruction previous(Instruction instruction) {
        Address at = instruction.getAddress();
        if (getFunctionAt(at) != null) {
            return null;
        }
        for (Reference reference : getReferencesTo(at)) {
            if (reference.getReferenceType().isFlow()) {
                return null;
            }
        }
        Instruction earlier = instruction.getPrevious();
        return earlier != null && at.equals(earlier.getFallThrough()) && !earlier.getFlowType().isCall() ? earlier : null;
    }
}
