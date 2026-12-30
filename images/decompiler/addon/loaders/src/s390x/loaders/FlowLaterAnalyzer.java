package s390x.loaders;

import ghidra.app.services.*;

/** The same as {@link FlowAnalyzer}, for functions that other analyzers find afterwards: exception tables, references, the user. */
public class FlowLaterAnalyzer extends FlowAnalyzer {
    public FlowLaterAnalyzer() { super("s390 Control Flow, later functions", "Follows functions that were found after the first pass", AnalyzerType.FUNCTION_ANALYZER, AnalysisPriority.FUNCTION_ANALYSIS); }
}
