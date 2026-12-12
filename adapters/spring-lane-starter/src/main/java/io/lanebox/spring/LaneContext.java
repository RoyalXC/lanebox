package io.lanebox.spring;

/** Thread-local storage holding the active swimlane tag and trace identifier. */
public final class LaneContext {

    private static final ThreadLocal<String> LANE_HOLDER = new ThreadLocal<>();
    private static final ThreadLocal<String> TRACE_HOLDER = new ThreadLocal<>();

    private LaneContext() {}

    public static void set(String laneTag, String traceId) {
        if (laneTag == null || laneTag.isBlank()) {
            LANE_HOLDER.remove();
        } else {
            LANE_HOLDER.set(laneTag.trim());
        }
        if (traceId == null || traceId.isBlank()) {
            TRACE_HOLDER.remove();
        } else {
            TRACE_HOLDER.set(traceId.trim());
        }
    }

    public static String getLane() {
        return LANE_HOLDER.get();
    }

    public static String getTraceId() {
        return TRACE_HOLDER.get();
    }

    public static void clear() {
        LANE_HOLDER.remove();
        TRACE_HOLDER.remove();
    }
}
