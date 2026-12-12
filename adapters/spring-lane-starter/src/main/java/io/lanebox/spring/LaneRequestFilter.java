package io.lanebox.spring;

import jakarta.servlet.FilterChain;
import jakarta.servlet.ServletException;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import org.slf4j.MDC;
import org.springframework.web.filter.OncePerRequestFilter;

import java.io.IOException;
import java.util.UUID;

/** Captures incoming swimlane and trace headers into ThreadLocal and MDC contexts. */
public class LaneRequestFilter extends OncePerRequestFilter {

    private final LaneBoxProperties props;

    public LaneRequestFilter(LaneBoxProperties props) {
        this.props = props;
    }

    @Override
    protected void doFilterInternal(
            HttpServletRequest request,
            HttpServletResponse response,
            FilterChain filterChain
    ) throws ServletException, IOException {
        String rawLane = request.getHeader(props.getHeaderName());
        String lane = rawLane == null ? "" : rawLane.trim();
        String traceId = request.getHeader("X-Trace-Id");
        if (traceId == null || traceId.isBlank()) {
            traceId = UUID.randomUUID().toString().replace("-", "").substring(0, 12);
        } else {
            traceId = traceId.trim();
        }

        LaneContext.set(lane, traceId);
        MDC.put("lane", lane.isEmpty() ? "baseline" : lane);
        MDC.put("traceId", traceId);
        response.setHeader("X-Trace-Id", traceId);
        response.setHeader("X-Lane-Served-By", props.getCurrentLane());
        try {
            filterChain.doFilter(request, response);
        } finally {
            LaneContext.clear();
            MDC.remove("lane");
            MDC.remove("traceId");
        }
    }
}
