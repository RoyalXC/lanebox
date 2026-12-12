package io.lanebox.demo.order;

import io.lanebox.spring.LaneBoxProperties;
import io.lanebox.spring.LaneContext;
import io.lanebox.spring.LaneServiceRouter;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Qualifier;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.client.RestTemplate;

import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;

@SpringBootApplication
@RestController
public class OrderApp {

    private static final Logger log = LoggerFactory.getLogger(OrderApp.class);

    private final LaneBoxProperties props;
    private final LaneServiceRouter router;
    private final RestTemplate restTemplate;
    private final ExecutorService jobPool = Executors.newCachedThreadPool();
    private final Map<Long, List<String>> logBuffers = new ConcurrentHashMap<>();
    private final Map<Long, Boolean> logDone = new ConcurrentHashMap<>();
    private final Map<Integer, Future<?>> runningJobs = new ConcurrentHashMap<>();

    public OrderApp(
            LaneBoxProperties props,
            LaneServiceRouter router,
            @Qualifier("laneRestTemplate") RestTemplate restTemplate
    ) {
        this.props = props;
        this.router = router;
        this.restTemplate = restTemplate;
    }

    public static void main(String[] args) {
        SpringApplication.run(OrderApp.class, args);
    }

    @GetMapping("/actuator/health")
    public Map<String, String> health() {
        return Map.of("status", "UP", "lane", props.getCurrentLane());
    }

    @GetMapping("/api/orders/{id}")
    @SuppressWarnings("unchecked")
    public Map<String, Object> getOrder(@PathVariable("id") String id) {
        LaneServiceRouter.Target userTarget = router.resolve("demo-user-service");
        log.info(
                "Handling order={} instanceLane={} downstream=demo-user-service targetMode={}",
                id, props.getCurrentLane(), userTarget.routeMode()
        );
        Map<String, Object> userResp = restTemplate.getForObject(
                userTarget.baseUrl() + "/api/users/42",
                Map.class
        );
        return Map.of(
                "orderId", id,
                "amount", "199.00",
                "service", "demo-order-service",
                "instanceLane", props.getCurrentLane(),
                "traceId", LaneContext.getTraceId() == null ? "" : LaneContext.getTraceId(),
                "downstream", Map.of(
                        "service", "demo-user-service",
                        "routeMode", userTarget.routeMode(),
                        "response", userResp == null ? Map.of() : userResp
                )
        );
    }

    @XxlJob("orderSyncDemoJob")
    public void orderSyncDemoJob(String params, List<String> logOut) {
        log.info("Running @XxlJob(orderSyncDemoJob) lane={} params={}", props.getCurrentLane(), params);
        logOut.add(Instant.now() + " [orderSyncDemoJob] started in lane=" + props.getCurrentLane() + " params=" + params);
        logOut.add(Instant.now() + " [orderSyncDemoJob] synced 3 orders cleanly");
        logOut.add("----------- xxl-job job execute end(finish) -----------");
        logOut.add("----------- result: handleCode=200, handleMsg=ok");
    }

    // Minimal XXL-JOB executor endpoints (/beat, /run, /log, /idleBeat, /kill) for local demo testing
    @PostMapping("/beat")
    public Map<String, Object> beat() {
        return Map.of("code", 200, "msg", "alive");
    }

    @PostMapping("/idleBeat")
    public Map<String, Object> idleBeat(@RequestBody Map<String, Object> body) {
        int jobId = ((Number) body.getOrDefault("jobId", 0)).intValue();
        Future<?> f = runningJobs.get(jobId);
        if (f != null && !f.isDone()) {
            return Map.of("code", 500, "msg", "job thread is running");
        }
        return Map.of("code", 200, "msg", "idle");
    }

    @PostMapping("/run")
    public Map<String, Object> run(@RequestBody Map<String, Object> body) {
        int jobId = ((Number) body.getOrDefault("jobId", 0)).intValue();
        long logId = ((Number) body.getOrDefault("logId", 1L)).longValue();
        String handler = String.valueOf(body.getOrDefault("executorHandler", ""));
        String params = String.valueOf(body.getOrDefault("executorParams", ""));
        List<String> lines = new CopyOnWriteArrayList<>();
        logBuffers.put(logId, lines);
        logDone.put(logId, false);
        Future<?> fut = jobPool.submit(() -> {
            try {
                if ("orderSyncDemoJob".equals(handler)) {
                    orderSyncDemoJob(params, lines);
                } else {
                    lines.add("Unknown demo handler: " + handler);
                    lines.add("----------- result: handleCode=500, handleMsg=handler not found");
                }
            } finally {
                logDone.put(logId, true);
                runningJobs.remove(jobId);
            }
        });
        runningJobs.put(jobId, fut);
        return Map.of("code", 200, "msg", "accepted");
    }

    @PostMapping("/log")
    public Map<String, Object> logTail(@RequestBody Map<String, Object> body) {
        long logId = ((Number) body.getOrDefault("logId", 1L)).longValue();
        int fromLine = Math.max(1, ((Number) body.getOrDefault("fromLineNum", 1)).intValue());
        List<String> all = new ArrayList<>(logBuffers.getOrDefault(logId, List.of()));
        boolean end = Boolean.TRUE.equals(logDone.getOrDefault(logId, true));
        int startIdx = Math.min(all.size(), fromLine - 1);
        List<String> slice = all.subList(startIdx, all.size());
        int toLine = startIdx + slice.size();
        return Map.of(
                "code", 200,
                "content", Map.of(
                        "fromLineNum", fromLine,
                        "toLineNum", toLine,
                        "logContent", String.join("\n", slice),
                        "isEnd", end
                )
        );
    }

    @PostMapping("/kill")
    public Map<String, Object> kill(@RequestBody Map<String, Object> body) {
        int jobId = ((Number) body.getOrDefault("jobId", 0)).intValue();
        Future<?> fut = runningJobs.remove(jobId);
        if (fut != null) {
            fut.cancel(true);
        }
        return Map.of("code", 200, "msg", "killed");
    }
}
