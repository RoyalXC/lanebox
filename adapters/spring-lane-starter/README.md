# LaneBox Spring Lane Starter

Lightweight Spring Boot 3 reference adapter showing how microservices propagate `X-Lane-Tag` + `X-Trace-Id` across HTTP calls and fall back to baseline instances when a downstream service is not deployed in the current swimlane.

## Usage

Add dependency:

```xml
<dependency>
  <groupId>io.lanebox</groupId>
  <artifactId>spring-lane-starter</artifactId>
  <version>0.1.0-SNAPSHOT</version>
</dependency>
```

Configure `application.yml`:

```yaml
lanebox:
  header-name: X-Lane-Tag
  current-lane: ${LANEBOX_TAG:baseline}
  routes:
    demo-user-service:
      baseline: http://demo-user-service:8082
```

Inject `LaneServiceRouter` and `RestTemplate` (`laneRestTemplate`) to automatically propagate headers and resolve lane-vs-baseline targets.
