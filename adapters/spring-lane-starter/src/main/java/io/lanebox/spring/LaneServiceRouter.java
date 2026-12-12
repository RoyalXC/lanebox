package io.lanebox.spring;

/** Resolves downstream service target URL with automatic baseline fallback when lane target is absent. */
public class LaneServiceRouter {

    public record Target(String baseUrl, String routeMode, String resolvedLane) {}

    private final LaneBoxProperties props;

    public LaneServiceRouter(LaneBoxProperties props) {
        this.props = props;
    }

    public Target resolve(String serviceName) {
        LaneBoxProperties.ServiceRoute route = props.getRoutes().get(serviceName);
        if (route == null) {
            throw new IllegalArgumentException("No LaneBox route configured for service: " + serviceName);
        }
        String activeLane = LaneContext.getLane();
        if (activeLane != null && !activeLane.isBlank()) {
            String laneUrl = route.getLanes().get(activeLane);
            if (laneUrl != null && !laneUrl.isBlank()) {
                return new Target(laneUrl.replaceAll("/+$", ""), "lane", activeLane);
            }
        }
        String baseline = route.getBaseline();
        if (baseline == null || baseline.isBlank()) {
            throw new IllegalStateException("Missing baseline URL for service: " + serviceName);
        }
        return new Target(baseline.replaceAll("/+$", ""), "baseline", "baseline");
    }
}
