FROM python:3.12-slim

LABEL org.opencontainers.image.source="https://github.com/RoyalXC/lanebox" \
      org.opencontainers.image.description="Lightweight side-car microservice test swimlanes & AI-native dev-test workbench" \
      org.opencontainers.image.licenses="Apache-2.0"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app

RUN useradd --system --create-home --shell /usr/sbin/nologin lanebox \
    && mkdir -p /var/lib/lanebox /etc/lanebox \
    && chown -R lanebox:lanebox /var/lib/lanebox /app

COPY lanebox /app/lanebox
COPY cli /app/cli
COPY mcp /app/mcp
COPY runtime /app/runtime
COPY lanebox.example.yaml /etc/lanebox/lanebox.yaml

USER lanebox

EXPOSE 18099

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:18099/api/v1/health', timeout=3).read()"]

CMD ["python3", "-m", "lanebox", "serve", "--config", "/etc/lanebox/lanebox.yaml", "--host", "0.0.0.0", "--port", "18099", "--data-dir", "/var/lib/lanebox"]
