// Prints the DOS exits and interrupt handlers a real-mode program's code names, and its unresolved indirect calls and jumps.
// @category Restoration

import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;

import ghidra.app.script.GhidraScript;
import ghidra.program.model.address.Address;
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
    private int printed;
    private int suppressed;

    @Override
    protected void run() throws Exception {
        if (getScriptArgs().length != 0) {
            throw new IllegalArgumentException("ReportDosCodeRoots takes no arguments.");
        }
        if (!(currentProgram.getAddressFactory().getDefaultAddressSpace() instanceof SegmentedAddressSpace)) {
            throw new IllegalArgumentException("ReportDosCodeRoots reads a real-mode program with segmented addresses.");
        }
        // Address order, and one row for a handler that several places install.
        Map<Address, String> roots = new TreeMap<>();
        List<String> open = new ArrayList<>();
        InstructionIterator instructions = currentProgram.getListing().getInstructions(true);
        while (instructions.hasNext()) {
            if (monitor.isCancelled()) {
                throw new InterruptedException("Code root report cancelled.");
            }
            Instruction instruction = instructions.next();
            Address at = instruction.getAddress();
            int interrupt = interrupt(instruction);
            if (interrupt == 0x20) {
                exit(roots, instruction, "INT 20h ends the program");
            } else if (interrupt == 0x21) {
                Integer service = value(instruction, "AH");
                if (service == null) {
                    open.add("service " + at + ": the value of AH is not a constant here");
                } else if (service == 0x4C || service == 0x31 || service == 0) {
                    exit(roots, instruction, String.format("INT 21h function %02Xh ends the program", service));
                } else if (service == 0x25) {
                    vector(roots, open, instruction);
                }
            } else if (interrupt < 0 && unresolved(instruction)) {
                Function function = getFunctionContaining(at);
                open.add("indirect " + at + ": " + instruction + " in "
                    + (function == null ? "no function" : function.getEntryPoint()));
            }
        }
        for (Map.Entry<Address, String> root : roots.entrySet()) {
            line("root: " + root.getValue().replace("@", root.getKey().toString()));
        }
        for (String each : open) {
            line(each);
        }
        if (suppressed > 0) {
            println("Stopped printing at " + MAX_LINES + " lines; " + suppressed + " more are not shown.");
        }
        println("Found " + roots.size() + " roots to apply and " + open.size() + " places to read by hand.");
    }

    private void line(String text) {
        if (printed < MAX_LINES) {
            println(text);
            printed++;
        } else {
            suppressed++;
        }
    }

    private void exit(Map<Address, String> roots, Instruction instruction, String reason) {
        if (instruction.hasFallthrough()) {
            roots.put(instruction.getAddress(), "exit\t@\t" + reason);
        }
    }

    /** DS:DX of function 25h. The handler is in the code's own segment only when DS was last loaded from CS. */
    private void vector(Map<Address, String> roots, List<String> open, Instruction instruction) {
        Address at = instruction.getAddress();
        Integer vector = value(instruction, "AL");
        Integer offset = value(instruction, "DX");
        String name = vector == null ? "an interrupt" : String.format("interrupt %02Xh", vector);
        if (offset == null) {
            open.add("vector " + at + ": sets " + name + " to an address that is not a constant here");
            return;
        }
        int segment = ((SegmentedAddress) at).getSegment();
        if (!dataSegmentIsCode(instruction)) {
            open.add(String.format("vector %s: sets %s to DS:%04X, and DS is not shown to be %04X here", at, name,
                offset, segment));
            return;
        }
        Address handler = ((SegmentedAddressSpace) at.getAddressSpace()).getAddress(segment, offset);
        if (!currentProgram.getMemory().getLoadedAndInitializedAddressSet().contains(handler)) {
            open.add("vector " + at + ": sets " + name + " to " + handler + ", outside the program");
        } else if (getFunctionAt(handler) == null) {
            roots.putIfAbsent(handler, "function\t@\thandler of " + name + ", set at " + at);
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

    private boolean unresolved(Instruction instruction) {
        if (!instruction.getFlowType().isComputed()
            || !(instruction.getFlowType().isCall() || instruction.getFlowType().isJump())
            || instruction.getMnemonicString().startsWith("INT")) {
            return false;
        }
        for (Reference reference : instruction.getReferencesFrom()) {
            if (reference.getReferenceType().isFlow()) {
                return false;
            }
        }
        return true;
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
