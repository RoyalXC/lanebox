FROM maven:3.9-eclipse-temurin-17 AS build
WORKDIR /build
COPY adapters/spring-lane-starter /build/adapters/spring-lane-starter
RUN mvn -B -q -f /build/adapters/spring-lane-starter/pom.xml install -DskipTests
COPY examples/spring-cloud-demo /build/demo
RUN mvn -B -q -f /build/demo/pom.xml package -DskipTests

FROM eclipse-temurin:17-jre-alpine
ARG MODULE=demo-order-service
WORKDIR /app
COPY --from=build /build/demo/${MODULE}/target/${MODULE}-0.1.0-SNAPSHOT.jar /app/app.jar
ENV JAVA_OPTS="-Xms128m -Xmx256m -XX:+UseSerialGC"
ENTRYPOINT ["sh", "-c", "if [ -n \"${COPY_ARTIFACT_TO:-}\" ]; then mkdir -p \"$(dirname \"$COPY_ARTIFACT_TO\")\" && cp -f /app/app.jar \"$COPY_ARTIFACT_TO\"; fi; exec java $JAVA_OPTS -jar /app/app.jar"]
