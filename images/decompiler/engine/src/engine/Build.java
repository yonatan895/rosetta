package engine;

import ghidra.GhidraApplicationLayout;
import ghidra.framework.*;
import ghidra.pcodeCPort.slgh_compile.SleighCompileLauncher;
import ghidra.util.*;
import java.io.File;
import java.util.*;

/** Compiles the two instruction files of a folder and reads its tables of functions. What was not understood goes to standard error. Arguments: GHIDRA FOLDER. */
public final class Build {
    public static void main(String[] a) throws Exception {
        ApplicationConfiguration c = new HeadlessGhidraApplicationConfiguration(); c.setInitializeLogging(false); Application.initializeApplication(new GhidraApplicationLayout(new File(a[0])), c);
        for (String n : new String[] { "s390x64", "s390x31" }) { int rc = SleighCompileLauncher.runMain(new String[] { a[1] + "/" + n + ".slaspec" }); if (rc != 0) System.exit(rc); }
        List<String> said = new ArrayList<>(); Msg.setErrorLogger(new DefaultErrorLogger() { @Override public void error(Object who, Object what) { said.add(String.valueOf(what)); } });
        Class.forName("s390x.loaders.Runtime"); // the add-on reads the tables here; a line that it does not understand it leaves out, and tells only its log
        said.forEach(System.err::println); System.exit(said.isEmpty() ? 0 : 1);
    }
}
