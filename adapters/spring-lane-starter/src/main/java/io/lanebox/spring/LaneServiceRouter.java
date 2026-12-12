package io.lanebox.spring;

import com.fasterxml.jackson.core.type.TypeReference;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.springframework.beans.factory.DisposableBean;

import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;

/** Resolves downstream service target URL with optional live control-plane sync and baseline fallback. */
public class LaneServiceRouter implements DisposableBean {

    public record Target(String baseUrl, String routeMode, String resolvedLane) {}

    private static final TypeReference<Map<String, Map<String, String>>> ROUTES_MAP_TYPE =
            new TypeReference<>() {};

    private final LaneBoxProperties props;
    private final ObjectMapper objectMapper;
    private final HttpClient httpClient;
    private final ConcurrentHashMap<String, Map<String, String>> dynamicRoutes = new ConcurrentHashMap<>();
    private final ScheduledExecutorService syncExecutor;

    public LaneServiceRouter(LaneBoxProperties props) {
        this(props, new ObjectMapper());
    }

    public LaneServiceRouter(LaneBoxProperties props, ObjectMapper objectMapper) {
        this.props = props;
        this.objectMapper = objectMapper == null ? new ObjectMapper() : objectMapper;
        this.httpClient = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(2)).build();

        String cpUrl = props.getControlPlaneUrl();
        long intervalMs = props.getSyncIntervalMs();
        if (cpUrl != null && !cpUrl.isBlank() && intervalMs > 0) {
            refreshFromControlPlane();
            this.syncExecutor = Executors.newSingleThreadScheduledExecutor(r -> {
                Thread t = new Thread(r, "lanebox-route-sync");
                t.setDaemon(true);
                return t;
            });
            this.syncExecutor.scheduleWithFixedDelay(
                    this::refreshFromControlPlane,
                    intervalMs,
                    intervalMs,
                    TimeUnit.MILLISECONDS
            );
        } else {
            this.syncExecutor = null;
        }
    }

    /** Pull latest `{service: {tag: baseUrl}}` map from the LaneBox control plane. */
    public boolean refreshFromControlPlane() {
        String cpUrl = props.getControlPlaneUrl();
        if (cpUrl == null || cpUrl.isBlank()) {
            return false;
        }
        String token = props.getControlPlaneToken();
        boolean hasToken = token != null && !token.isBlank();
        String endpoint = cpUrl + (hasToken ? "/api/v1/routes" : "/internal/routes");
        try {
            HttpRequest.Builder reqBuilder = HttpRequest.newBuilder()
                    .uri(URI.create(endpoint))
                    .timeout(Duration.ofSeconds(3))
                    .header("Accept", "application/json")
                    .GET();
            if (hasToken) {
                reqBuilder.header("Authorization", "Bearer " + token);
            }
            HttpResponse<String> resp = httpClient.send(reqBuilder.build(), HttpResponse.BodyHandlers.ofString());
            if (resp.statusCode() != 200 || resp.body() == null || resp.body().isBlank()) {
                return false;
            }
            JsonNode root = objectMapper.readTree(resp.body());
            JsonNode routesNode = root.get("routes");
            if (routesNode == null || !routesNode.isObject()) {
                return false;
            }
            Map<String, Map<String, String>> parsed = objectMapper.convertValue(routesNode, ROUTES_MAP_TYPE);
            dynamicRoutes.clear();
            if (parsed != null) {
                parsed.forEach((svc, lanes) -> {
                    if (svc != null && lanes != null) {
                        dynamicRoutes.put(svc, new ConcurrentHashMap<>(lanes));
                    }
                });
            }
            return true;
        } catch (Exception ignored) {
            return false;
        }
    }

    public Target resolve(String serviceName) {
        LaneBoxProperties.ServiceRoute route = props.getRoutes().get(serviceName);
        String activeLane = LaneContext.getLane();
        if (activeLane != null && !activeLane.isBlank()) {
            Map<String, String> dynForSvc = dynamicRoutes.get(serviceName);
            if (dynForSvc != null) {
                String dynUrl = dynForSvc.get(activeLane);
                if (dynUrl != null && !dynUrl.isBlank()) {
                    return new Target(dynUrl.replaceAll("/+$", ""), "lane", activeLane);
                }
            }
            if (route != null) {
                String staticUrl = route.getLanes().get(activeLane);
                if (staticUrl != null && !staticUrl.isBlank()) {
                    return new Target(staticUrl.replaceAll("/+$", ""), "lane", activeLane);
                }
            }
        }
        if (route == null) {
            throw new IllegalArgumentException("No LaneBox route configured for service: " + serviceName);
        }
        String baseline = route.getBaseline();
        if (baseline == null || baseline.isBlank()) {
            throw new IllegalStateException("Missing baseline URL for service: " + serviceName);
        }
        return new Target(baseline.replaceAll("/+$", ""), "baseline", "baseline");
    }

    @Override
    public void destroy() {
        if (syncExecutor != null) {
            syncExecutor.shutdownNow();
        }
    }
}
