# LaneBox Spring Lane Starter

Lightweight Spring Boot 3 reference adapter showing how microservices propagate `X-Lane-Tag` + `X-Trace-Id` across HTTP calls, sync live swimlane routes from the control plane without Nacos, and fall back to shared baseline instances automatically.

## Usage

Add dependency:

```xml
<dependency>
  <groupId>io.lanebox</groupId>
  <artifactId>spring-lane-starter</artifactId>
  <version>0.4.1</version>
</dependency>
```

Configure `application.yml` (static fallback URLs + optional live control-plane sync for zero-Nacos environments):

```yaml
lanebox:
  header-name: X-Lane-Tag
  current-lane: ${LANEBOX_TAG:baseline}
  control-plane-url: ${LANEBOX_CONTROL_URL:}
  control-plane-token: ${LANEBOX_CONTROL_TOKEN:}
  sync-interval-ms: 5000
  routes:
    demo-user-service:
      baseline: http://demo-user-service:8082
```

Inject `LaneServiceRouter` and `RestTemplate` (`laneRestTemplate`) to propagate headers automatically and resolve dynamic/static swimlane targets with clean baseline fallback.
