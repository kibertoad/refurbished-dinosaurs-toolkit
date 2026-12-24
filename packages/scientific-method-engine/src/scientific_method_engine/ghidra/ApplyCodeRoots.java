// Marks DOS exits and creates functions at the addresses a list gives, before the analysis reads the program.
// @category Restoration

import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

import ghidra.app.cmd.disassemble.DisassembleCommand;
import ghidra.app.script.GhidraScript;
import ghidra.program.model.address.Address;
import ghidra.program.model.address.AddressSet;
import ghidra.program.model.listing.FlowOverride;
import ghidra.program.model.listing.Function;
import ghidra.program.model.listing.Instruction;

public class ApplyCodeRoots extends GhidraScript {
    private static final String HEADER = "kind\taddress\treason";

    @Override
    protected void run() throws Exception {
        String[] arguments = getScriptArgs();
        if (arguments.length != 1) {
            throw new IllegalArgumentException("Supply the path of the program's code roots, a .tsv file.");
        }
        List<String> lines = Files.readAllLines(Path.of(arguments[0]));
        if (lines.isEmpty() || !lines.get(0).equals(HEADER)) {
            throw new IllegalArgumentException("The first line must be kind, address and reason, separated by tabs.");
        }

        // Every row is checked before anything changes, so a refused list leaves the program as it was.
        Map<Address, String> kinds = new LinkedHashMap<>();
        for (int i = 1; i < lines.size(); i++) {
            String[] cells = lines.get(i).split("\t", -1);
            String where = "Line " + (i + 1) + ": ";
            if (cells.length != 3 || cells[2].isBlank()) {
                throw new IllegalArgumentException(where + "a root has a kind, an address and a reason.");
            }
            if (!cells[0].equals("exit") && !cells[0].equals("function")) {
                throw new IllegalArgumentException(where + "the kind is exit or function, not " + cells[0] + ".");
            }
            Address address = toAddr(cells[1]);
            if (address == null || !currentProgram.getMemory().getLoadedAndInitializedAddressSet().contains(address)) {
                throw new IllegalArgumentException(where + cells[1] + " is not in the program's initialized memory.");
            }
            if (kinds.putIfAbsent(address, cells[0]) != null) {
                throw new IllegalArgumentException(where + cells[1] + " is listed twice.");
            }
            if (cells[0].equals("exit")) {
                byte[] code = getBytes(address, 2);
                if (code[0] != (byte) 0xCD || (code[1] != 0x20 && code[1] != 0x21)) {
                    throw new IllegalArgumentException(where + "no INT 20h or INT 21h at " + cells[1] + ".");
                }
            }
        }

        // Exits come first, so that no function made here reads past one.
        List<Address> functions = new ArrayList<>();
        int exits = 0;
        for (Map.Entry<Address, String> root : kinds.entrySet()) {
            Address address = root.getKey();
            if (root.getValue().equals("function")) {
                functions.add(address);
                continue;
            }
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
            exits++;
        }
        for (Address address : functions) {
            disassemble(address);
            Function function = getFunctionAt(address);
            if (getInstructionAt(address) == null || (function == null && createFunction(address, null) == null)) {
                throw new IllegalStateException("Could not create a function at " + address + ".");
            }
        }
        println("Applied " + exits + " exits and " + functions.size() + " functions.");
    }
}
