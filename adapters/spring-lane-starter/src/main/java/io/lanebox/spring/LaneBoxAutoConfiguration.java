package io.lanebox.spring;

import org.springframework.boot.autoconfigure.AutoConfiguration;
import org.springframework.boot.autoconfigure.condition.ConditionalOnMissingBean;
import org.springframework.boot.context.properties.EnableConfigurationProperties;
import org.springframework.context.annotation.Bean;
import org.springframework.web.client.RestTemplate;

import java.util.List;

/** Spring Boot auto-configuration wiring LaneBox filter, router, and interceptor-backed RestTemplate. */
@AutoConfiguration
@EnableConfigurationProperties(LaneBoxProperties.class)
public class LaneBoxAutoConfiguration {

    @Bean
    @ConditionalOnMissingBean
    public LaneRequestFilter laneRequestFilter(LaneBoxProperties props) {
        return new LaneRequestFilter(props);
    }

    @Bean
    @ConditionalOnMissingBean
    public LaneServiceRouter laneServiceRouter(LaneBoxProperties props) {
        return new LaneServiceRouter(props);
    }

    @Bean
    @ConditionalOnMissingBean
    public LaneRestClientInterceptor laneRestClientInterceptor(LaneBoxProperties props) {
        return new LaneRestClientInterceptor(props);
    }

    @Bean
    @ConditionalOnMissingBean
    public RestTemplate laneRestTemplate(LaneRestClientInterceptor interceptor) {
        RestTemplate rt = new RestTemplate();
        rt.setInterceptors(List.of(interceptor));
        return rt;
    }
}
