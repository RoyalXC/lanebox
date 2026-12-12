FROM maven:3.9-eclipse-temurin-17 AS build
ARG MODULE=demo-order-service
WORKDIR /build
COPY adapters/spring-lane-starter /build/adapters/spring-lane-starter
RUN mvn -B -q -f /build/adapters/spring-lane-starter/pom.xml install -DskipTests
COPY examples/spring-cloud-demo /build/demo
RUN mvn -B -q -f /build/demo/pom.xml package -pl ${MODULE} -am -DskipTests \
    && mkdir -p /out \
    && cp "$(find /build/demo/${MODULE}/target -maxdepth 1 -name '*.jar' ! -name '*.original' | head -n 1)" /out/app.jar

FROM eclipse-temurin:17-jre-alpine
WORKDIR /app
COPY --from=build /out/app.jar /app/app.jar
ENV JAVA_OPTS="-Xms128m -Xmx256m -XX:+UseSerialGC"
ENTRYPOINT ["sh", "-c", "if [ -n \"${COPY_ARTIFACT_TO:-}\" ]; then mkdir -p \"$(dirname \"$COPY_ARTIFACT_TO\")\" && cp -f /app/app.jar \"$COPY_ARTIFACT_TO\"; fi; exec java $JAVA_OPTS -jar /app/app.jar"]
