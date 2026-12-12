package io.lanebox.spring;

import com.fasterxml.jackson.databind.ObjectMapper;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.boot.autoconfigure.AutoConfiguration;
import org.springframework.boot.autoconfigure.condition.ConditionalOnMissingBean;
import org.springframework.boot.context.properties.EnableConfigurationProperties;
import org.springframework.context.annotation.Bean;
import org.springframework.web.client.RestTemplate;

import java.util.List;

/** Spring Boot auto-configuration wiring LaneBox filter, dynamic/static router, and interceptor-backed RestTemplate. */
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
    public LaneServiceRouter laneServiceRouter(
            LaneBoxProperties props,
            ObjectProvider<ObjectMapper> mapperProvider
    ) {
        return new LaneServiceRouter(props, mapperProvider.getIfAvailable(ObjectMapper::new));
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
