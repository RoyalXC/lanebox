package io.lanebox.spring;

import com.sun.net.httpserver.HttpServer;
import org.junit.jupiter.api.Test;
import org.springframework.http.HttpHeaders;
import org.springframework.http.HttpRequest;
import org.springframework.http.client.ClientHttpRequestExecution;
import org.springframework.http.client.ClientHttpResponse;
import org.springframework.mock.http.client.MockClientHttpRequest;
import org.springframework.mock.http.client.MockClientHttpResponse;
import org.springframework.mock.web.MockFilterChain;
import org.springframework.mock.web.MockHttpServletRequest;
import org.springframework.mock.web.MockHttpServletResponse;

import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.atomic.AtomicReference;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertTrue;

class LaneBoxStarterTests {

    @Test
    void staticRoutingHitsLaneOrFallsBackToBaseline() {
        LaneBoxProperties props = new LaneBoxProperties();
        LaneBoxProperties.ServiceRoute route = new LaneBoxProperties.ServiceRoute();
        route.setBaseline("http://order-baseline:8080/");
        route.getLanes().put("feat-a", "http://order-feat-a:8080/");
        props.getRoutes().put("order-service", route);

        LaneServiceRouter router = new LaneServiceRouter(props);
        try {
            LaneContext.set("feat-a", "trace-123");
            LaneServiceRouter.Target hit = router.resolve("order-service");
            assertEquals("http://order-feat-a:8080", hit.baseUrl());
            assertEquals("lane", hit.routeMode());

            LaneContext.set("other-lane", "trace-123");
            LaneServiceRouter.Target fallback = router.resolve("order-service");
            assertEquals("http://order-baseline:8080", fallback.baseUrl());
            assertEquals("baseline", fallback.routeMode());
        } finally {
            LaneContext.clear();
            router.destroy();
        }
    }

    @Test
    void dynamicRoutesSyncFromControlPlaneWithoutNacos() throws Exception {
        HttpServer srv = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        AtomicReference<String> seenAuth = new AtomicReference<>("");
        srv.createContext("/api/v1/routes", exchange -> {
            seenAuth.set(exchange.getRequestHeaders().getFirst("Authorization"));
            byte[] payload = """
                    {"ok":true,"lane_header":"X-Lane-Tag","routes":{"order-service":{"feat-dyn":"http://127.0.0.1:18105"}}}
                    """.getBytes(StandardCharsets.UTF_8);
            exchange.getResponseHeaders().add("Content-Type", "application/json");
            exchange.sendResponseHeaders(200, payload.length);
            try (OutputStream os = exchange.getResponseBody()) {
                os.write(payload);
            }
        });
        srv.start();
        int port = srv.getAddress().getPort();

        LaneBoxProperties props = new LaneBoxProperties();
        props.setControlPlaneUrl("http://127.0.0.1:" + port);
        props.setControlPlaneToken("starter-test-tok");
        props.setSyncIntervalMs(0L);
        LaneBoxProperties.ServiceRoute route = new LaneBoxProperties.ServiceRoute();
        route.setBaseline("http://order-baseline:8080");
        props.getRoutes().put("order-service", route);

        LaneServiceRouter router = new LaneServiceRouter(props);
        try {
            assertTrue(router.refreshFromControlPlane());
            assertEquals("Bearer starter-test-tok", seenAuth.get());
            LaneContext.set("feat-dyn", "tr-9");
            LaneServiceRouter.Target hit = router.resolve("order-service");
            assertEquals("http://127.0.0.1:18105", hit.baseUrl());
            assertEquals("lane", hit.routeMode());
            assertEquals("feat-dyn", hit.resolvedLane());
        } finally {
            LaneContext.clear();
            router.destroy();
            srv.stop(0);
        }
    }

    @Test
    void filterAndInterceptorPropagateHeadersAndCleanThreadLocal() throws Exception {
        LaneBoxProperties props = new LaneBoxProperties();
        props.setCurrentLane("feat-pay");

        LaneRequestFilter filter = new LaneRequestFilter(props);
        MockHttpServletRequest req = new MockHttpServletRequest("GET", "/api/orders/1");
        req.addHeader("X-Lane-Tag", "feat-pay");
        req.addHeader("X-Trace-Id", "abc123def456");
        MockHttpServletResponse resp = new MockHttpServletResponse();

        AtomicReference<String> capturedCtxLane = new AtomicReference<>();
        AtomicReference<HttpHeaders> outboundHeaders = new AtomicReference<>();
        LaneRestClientInterceptor interceptor = new LaneRestClientInterceptor(props);

        MockFilterChain chain = new MockFilterChain() {
            @Override
            public void doFilter(jakarta.servlet.ServletRequest request, jakarta.servlet.ServletResponse response) {
                capturedCtxLane.set(LaneContext.getLane());
                try {
                    HttpRequest outReq = new MockClientHttpRequest(org.springframework.http.HttpMethod.GET, URI.create("http://downstream/api"));
                    ClientHttpRequestExecution exec = (r, b) -> {
                        outboundHeaders.set(r.getHeaders());
                        return new MockClientHttpResponse(new byte[0], 200);
                    };
                    ClientHttpResponse ignored = interceptor.intercept(outReq, new byte[0], exec);
                } catch (Exception e) {
                    throw new RuntimeException(e);
                }
            }
        };

        filter.doFilter(req, resp, chain);
        assertEquals("feat-pay", capturedCtxLane.get());
        assertEquals("abc123def456", resp.getHeader("X-Trace-Id"));
        assertEquals("feat-pay", resp.getHeader("X-Lane-Served-By"));
        assertEquals("feat-pay", outboundHeaders.get().getFirst("X-Lane-Tag"));
        assertEquals("abc123def456", outboundHeaders.get().getFirst("X-Trace-Id"));
        assertNull(LaneContext.getLane());
        assertNull(LaneContext.getTraceId());
    }
}
