package io.lanebox.spring;

import org.springframework.http.HttpRequest;
import org.springframework.http.client.ClientHttpRequestExecution;
import org.springframework.http.client.ClientHttpRequestInterceptor;
import org.springframework.http.client.ClientHttpResponse;

import java.io.IOException;

/** Propagates active swimlane and trace headers to downstream HTTP calls. */
public class LaneRestClientInterceptor implements ClientHttpRequestInterceptor {

    private final LaneBoxProperties props;

    public LaneRestClientInterceptor(LaneBoxProperties props) {
        this.props = props;
    }

    @Override
    public ClientHttpResponse intercept(
            HttpRequest request,
            byte[] body,
            ClientHttpRequestExecution execution
    ) throws IOException {
        String lane = LaneContext.getLane();
        if (lane != null && !lane.isBlank() && !request.getHeaders().containsKey(props.getHeaderName())) {
            request.getHeaders().set(props.getHeaderName(), lane);
        }
        String traceId = LaneContext.getTraceId();
        if (traceId != null && !traceId.isBlank() && !request.getHeaders().containsKey("X-Trace-Id")) {
            request.getHeaders().set("X-Trace-Id", traceId);
        }
        return execution.execute(request, body);
    }
}
