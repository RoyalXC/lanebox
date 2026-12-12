package io.lanebox.spring;

import org.springframework.boot.context.properties.ConfigurationProperties;

import java.util.HashMap;
import java.util.Map;

/** Configuration properties binding downstream swimlane vs baseline routing and optional control-plane sync. */
@ConfigurationProperties(prefix = "lanebox")
public class LaneBoxProperties {

    private String headerName = "X-Lane-Tag";
    private String currentLane = "baseline";
    private String controlPlaneUrl = "";
    private String controlPlaneToken = "";
    private long syncIntervalMs = 5000L;
    private Map<String, ServiceRoute> routes = new HashMap<>();

    public String getHeaderName() {
        return headerName;
    }

    public void setHeaderName(String headerName) {
        if (headerName != null && !headerName.isBlank()) {
            this.headerName = headerName.trim();
        }
    }

    public String getCurrentLane() {
        return currentLane;
    }

    public void setCurrentLane(String currentLane) {
        if (currentLane != null && !currentLane.isBlank()) {
            this.currentLane = currentLane.trim();
        }
    }

    public String getControlPlaneUrl() {
        return controlPlaneUrl;
    }

    public void setControlPlaneUrl(String controlPlaneUrl) {
        this.controlPlaneUrl = controlPlaneUrl == null ? "" : controlPlaneUrl.trim().replaceAll("/+$", "");
    }

    public String getControlPlaneToken() {
        return controlPlaneToken;
    }

    public void setControlPlaneToken(String controlPlaneToken) {
        this.controlPlaneToken = controlPlaneToken == null ? "" : controlPlaneToken.trim();
    }

    public long getSyncIntervalMs() {
        return syncIntervalMs;
    }

    public void setSyncIntervalMs(long syncIntervalMs) {
        this.syncIntervalMs = Math.max(0L, syncIntervalMs);
    }

    public Map<String, ServiceRoute> getRoutes() {
        return routes;
    }

    public void setRoutes(Map<String, ServiceRoute> routes) {
        this.routes = routes == null ? new HashMap<>() : routes;
    }

    public static class ServiceRoute {
        private String baseline = "";
        private Map<String, String> lanes = new HashMap<>();

        public String getBaseline() {
            return baseline;
        }

        public void setBaseline(String baseline) {
            this.baseline = baseline == null ? "" : baseline.trim();
        }

        public Map<String, String> getLanes() {
            return lanes;
        }

        public void setLanes(Map<String, String> lanes) {
            this.lanes = lanes == null ? new HashMap<>() : lanes;
        }
    }
}
