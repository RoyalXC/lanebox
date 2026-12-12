package io.lanebox.demo.user;

import io.lanebox.spring.LaneBoxProperties;
import io.lanebox.spring.LaneContext;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.RestController;

import java.util.Map;

@SpringBootApplication
@RestController
public class UserApp {

    private static final Logger log = LoggerFactory.getLogger(UserApp.class);
    private final LaneBoxProperties props;

    public UserApp(LaneBoxProperties props) {
        this.props = props;
    }

    public static void main(String[] args) {
        SpringApplication.run(UserApp.class, args);
    }

    @GetMapping("/actuator/health")
    public Map<String, String> health() {
        return Map.of("status", "UP", "lane", props.getCurrentLane());
    }

    @GetMapping("/api/users/{id}")
    public Map<String, Object> getUser(@PathVariable("id") String id) {
        log.info("Serving user={} requestLane={} instanceLane={}", id, LaneContext.getLane(), props.getCurrentLane());
        return Map.of(
                "userId", id,
                "name", "Alice Example",
                "service", "demo-user-service",
                "instanceLane", props.getCurrentLane(),
                "incomingLaneHeader", LaneContext.getLane() == null ? "" : LaneContext.getLane(),
                "traceId", LaneContext.getTraceId() == null ? "" : LaneContext.getTraceId()
        );
    }
}
