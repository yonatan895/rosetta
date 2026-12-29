package engine;

import ghidra.GhidraApplicationLayout;
import ghidra.framework.*;
import ghidra.pcodeCPort.slgh_compile.SleighCompileLauncher;
import java.io.File;

/** Compiles the two instruction files of a folder. Arguments: GHIDRA FOLDER. */
public final class Build {
    public static void main(String[] a) throws Exception {
        ApplicationConfiguration c = new HeadlessGhidraApplicationConfiguration(); c.setInitializeLogging(false); Application.initializeApplication(new GhidraApplicationLayout(new File(a[0])), c);
        for (String n : new String[] { "s390x64", "s390x31" }) { int rc = SleighCompileLauncher.runMain(new String[] { a[1] + "/" + n + ".slaspec" }); if (rc != 0) System.exit(rc); }
        System.exit(0);
    }
}
