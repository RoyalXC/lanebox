package io.lanebox.demo.gateway;

import io.lanebox.spring.LaneContext;
import io.lanebox.spring.LaneServiceRouter;
import org.springframework.beans.factory.annotation.Qualifier;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.client.RestTemplate;

import java.util.Map;

@SpringBootApplication
@RestController
public class GatewayApp {

    private final LaneServiceRouter router;
    private final RestTemplate restTemplate;

    public GatewayApp(LaneServiceRouter router, @Qualifier("laneRestTemplate") RestTemplate restTemplate) {
        this.router = router;
        this.restTemplate = restTemplate;
    }

    public static void main(String[] args) {
        SpringApplication.run(GatewayApp.class, args);
    }

    @GetMapping("/actuator/health")
    public Map<String, String> health() {
        return Map.of("status", "UP", "service", "demo-gateway");
    }

    @GetMapping("/api/orders/{id}")
    @SuppressWarnings("unchecked")
    public Map<String, Object> proxyOrder(@PathVariable("id") String id) {
        LaneServiceRouter.Target target = router.resolve("demo-order-service");
        Map<String, Object> downstream = restTemplate.getForObject(target.baseUrl() + "/api/orders/" + id, Map.class);
        return Map.of(
                "gatewayRouteMode", target.routeMode(),
                "gatewayResolvedLane", target.resolvedLane(),
                "requestedLane", LaneContext.getLane() == null ? "" : LaneContext.getLane(),
                "traceId", LaneContext.getTraceId() == null ? "" : LaneContext.getTraceId(),
                "payload", downstream == null ? Map.of() : downstream
        );
    }

    @GetMapping("/api/users/{id}")
    @SuppressWarnings("unchecked")
    public Map<String, Object> proxyUser(@PathVariable("id") String id) {
        LaneServiceRouter.Target target = router.resolve("demo-user-service");
        Map<String, Object> downstream = restTemplate.getForObject(target.baseUrl() + "/api/users/" + id, Map.class);
        return Map.of(
                "gatewayRouteMode", target.routeMode(),
                "gatewayResolvedLane", target.resolvedLane(),
                "requestedLane", LaneContext.getLane() == null ? "" : LaneContext.getLane(),
                "traceId", LaneContext.getTraceId() == null ? "" : LaneContext.getTraceId(),
                "payload", downstream == null ? Map.of() : downstream
        );
    }
}
