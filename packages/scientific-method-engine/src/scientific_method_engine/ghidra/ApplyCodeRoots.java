// Marks DOS exits and creates functions at the addresses a list gives, before the analysis reads the program.
// @category Restoration

import java.nio.file.Files;
import java.nio.file.Path;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Set;

import ghidra.app.cmd.disassemble.DisassembleCommand;
import ghidra.app.util.headless.HeadlessScript;
import ghidra.program.model.address.Address;
import ghidra.program.model.address.AddressSet;
import ghidra.program.model.listing.FlowOverride;
import ghidra.program.model.listing.Function;
import ghidra.program.model.listing.Instruction;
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
            apply(exits, functions);
        } catch (Exception failure) {
            // Undoes the rows applied so far, so a refused list leaves the program as it was.
            end(false);
            throw failure;
        }
        println("Applied " + exits.size() + " exits and " + functions.size() + " functions.");
    }

    private void apply(Set<Address> exits, Set<Address> functions) throws Exception {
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
        for (Address address : functions) {
            disassemble(address);
            Function function = getFunctionAt(address);
            if (getInstructionAt(address) == null || (function == null && createFunction(address, null) == null)) {
                throw new IllegalStateException("Could not create a function at " + address + ".");
            }
        }
    }
}
