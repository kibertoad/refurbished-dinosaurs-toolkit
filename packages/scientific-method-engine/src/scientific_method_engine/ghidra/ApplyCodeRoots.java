// Marks DOS exits, sets the targets of indirect jumps and creates functions from a list, before the analysis reads the program.
// @category Restoration

import java.nio.file.Files;
import java.nio.file.Path;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

import ghidra.app.cmd.disassemble.DisassembleCommand;
import ghidra.app.util.headless.HeadlessScript;
import ghidra.program.model.address.Address;
import ghidra.program.model.address.AddressSet;
import ghidra.program.model.listing.FlowOverride;
import ghidra.program.model.listing.Function;
import ghidra.program.model.listing.Instruction;
import ghidra.program.model.symbol.RefType;
import ghidra.program.model.symbol.SourceType;
import ghidra.program.util.GhidraProgramUtilities;

/** A HeadlessScript, because analyzeHeadless analyses the program after any other kind of script has failed. */
public class ApplyCodeRoots extends HeadlessScript {
    private static final String HEADER = "kind\taddress\treason";

    @Override
    protected void run() throws Exception {
        String[] arguments = getScriptArgs();
        if (arguments.length != 1) {
            throw new IllegalArgumentException("Supply the path of the program's code roots, a .tsv file.");
        }
        if (GhidraProgramUtilities.isAnalyzed(currentProgram)) {
            throw new IllegalStateException("The program is already analysed. Import it into a new project.");
        }
        List<String> lines = Files.readAllLines(Path.of(arguments[0]));
        // A file saved with a UTF-8 byte order mark keeps it on its first line.
        if (lines.isEmpty() || !lines.get(0).replaceFirst("^\uFEFF", "").equals(HEADER)) {
            throw new IllegalArgumentException("The first line must be kind, address and reason, separated by tabs.");
        }

        // An address can be both, as a handler whose first instruction is INT 20h is.
        Set<Address> exits = new LinkedHashSet<>();
        Set<Address> functions = new LinkedHashSet<>();
        Map<Address, Set<Address>> jumps = new LinkedHashMap<>();
        for (int i = 1; i < lines.size(); i++) {
            String[] cells = lines.get(i).split("\t", -1);
            String where = "Line " + (i + 1) + ": ";
            if (cells.length != 3 || cells[2].isBlank()) {
                throw new IllegalArgumentException(where + "a root has a kind, an address and a reason.");
            }
            if (cells[0].equals("jump")) {
                if (!cells[1].matches("[^ >]+ -> [^ >]+( [^ >]+)*")) {
                    throw new IllegalArgumentException(where + "a jump is its address, ' -> ' and its targets separated by single spaces.");
                }
                String[] ends = cells[1].split(" -> ");
                Set<Address> targets = new LinkedHashSet<>();
                for (String target : ends[1].split(" ")) {
                    if (!targets.add(address(where, target))) {
                        throw new IllegalArgumentException(where + "the target " + target + " is listed twice.");
                    }
                }
                if (jumps.putIfAbsent(address(where, ends[0]), targets) != null) {
                    throw new IllegalArgumentException(where + "the jump " + ends[0] + " is listed twice.");
                }
                continue;
            }
            if (!cells[0].equals("exit") && !cells[0].equals("function")) {
                throw new IllegalArgumentException(where + "the kind is exit, function or jump, not " + cells[0] + ".");
            }
            Address address = address(where, cells[1]);
            if (!(cells[0].equals("exit") ? exits : functions).add(address)) {
                throw new IllegalArgumentException(where + "the " + cells[0] + " " + cells[1] + " is listed twice.");
            }
            if (cells[0].equals("exit")) {
                byte[] code = getBytes(address, 2);
                if (code[0] != (byte) 0xCD || (code[1] != 0x20 && code[1] != 0x21 && code[1] != 0x27)) {
                    throw new IllegalArgumentException(where + "no INT 20h, INT 21h or INT 27h at " + cells[1] + ".");
                }
            }
        }

        try {
            apply(exits, jumps, functions);
        } catch (Exception failure) {
            // Undoes the rows applied so far, so a refused list leaves the program as it was.
            end(false);
            throw failure;
        }
        println("Applied " + exits.size() + " exits, " + jumps.size() + " jumps and " + functions.size() + " functions.");
    }

    private Address address(String where, String text) {
        Address address = toAddr(text);
        if (address == null || !currentProgram.getMemory().getLoadedAndInitializedAddressSet().contains(address)) {
            throw new IllegalArgumentException(where + text + " is not in the program's initialized memory.");
        }
        return address;
    }

    private void apply(Set<Address> exits, Map<Address, Set<Address>> jumps, Set<Address> functions) throws Exception {
        // Exits come first, so that no function made here reads past one.
        for (Address address : exits) {
            // Only the interrupt itself is decoded, so that the analysis meets it with its override.
            new DisassembleCommand(address, new AddressSet(address, address.add(1)), false)
                .applyTo(currentProgram, monitor);
            Instruction exit = getInstructionAt(address);
            if (exit == null) {
                throw new IllegalStateException("Could not decode the exit at " + address + ".");
            }
            exit.setFlowOverride(FlowOverride.CALL_RETURN);
            if (exit.hasFallthrough()) {
                throw new IllegalStateException("The exit at " + address + " still falls through.");
            }
        }
        for (Map.Entry<Address, Set<Address>> each : jumps.entrySet()) {
            Address address = each.getKey();
            // Of the jump, too, only the instruction is decoded, so that its function is read from its start.
            new DisassembleCommand(address, new AddressSet(address), false).applyTo(currentProgram, monitor);
            Instruction jump = getInstructionAt(address);
            if (jump == null || !jump.getFlowType().isJump() || !jump.getFlowType().isComputed()) {
                throw new IllegalStateException("No indirect jump at " + address + ".");
            }
            for (Address target : each.getValue()) {
                jump.addMnemonicReference(target, RefType.COMPUTED_JUMP, SourceType.USER_DEFINED);
            }
        }
        for (Map.Entry<Address, Set<Address>> each : jumps.entrySet()) {
            for (Address target : each.getValue()) {
                disassemble(target);
                if (getInstructionAt(target) == null) {
                    throw new IllegalStateException("Could not decode the target " + target + " of the jump at " + each.getKey() + ".");
                }
            }
        }
        for (Address address : functions) {
            disassemble(address);
            Function function = getFunctionAt(address);
            if (getInstructionAt(address) == null || (function == null && createFunction(address, null) == null)) {
                throw new IllegalStateException("Could not create a function at " + address + ".");
            }
        }
    }
}
