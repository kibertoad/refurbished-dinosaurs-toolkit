// Checks the real-mode CS patch on the test program that ghidra-patch writes.

import java.math.BigInteger;

import ghidra.app.script.GhidraScript;
import ghidra.program.model.address.Address;
import ghidra.program.model.lang.Register;
import ghidra.program.model.symbol.Reference;
import ghidra.program.util.SymbolicPropogator;

public class CheckRealModeCs extends GhidraScript {
    @Override
    protected void run() throws Exception {
        String loaded = SymbolicPropogator.class.getProtectionDomain().getCodeSource().getLocation().getPath();
        if (!loaded.contains("/Ghidra/patch")) {
            throw new IllegalStateException("SymbolicPropogator was loaded from " + loaded);
        }
        expect("1000:0005", "1000:0040");
        expect("1010:0000", "1010:0040");
        expect("1010:0008", "0000:046c");
        Register cs = currentProgram.getRegister("CS");
        BigInteger fallback = currentProgram.getProgramContext().getValue(cs, toAddr("3000:0000"), false);
        if (!BigInteger.valueOf(0x3000).equals(fallback)) {
            throw new IllegalStateException("CS at 3000:0000 is " + fallback + " where no loader set it");
        }
        println("The real-mode CS patch works.");
    }

    private void expect(String from, String to) {
        Address target = toAddr(to);
        StringBuilder found = new StringBuilder();
        for (Reference reference : getReferencesFrom(toAddr(from))) {
            if (reference.getToAddress().equals(target)) {
                return;
            }
            found.append(' ').append(reference.getToAddress());
        }
        throw new IllegalStateException("The read at " + from + " has no reference to " + to + ", only:" + found);
    }
}
