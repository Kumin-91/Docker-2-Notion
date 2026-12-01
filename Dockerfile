# __________Build stage__________
FROM python:3.14-slim-trixie AS builder

WORKDIR /app

RUN apt-get update && \
    apt-get install -y build-essential libffi-dev && \
    rm -rf /var/lib/apt/lists/*

COPY . .
RUN pip install --no-cache-dir -r requirements.txt
RUN pip install --no-cache-dir pyinstaller==6.22.3 && pyinstaller --version

RUN pyinstaller --onefile --name Docker-2-Notion --clean main.py

# __________Runtime stage__________
FROM debian:trixie-slim

WORKDIR /app

ENV TZ=Asia/Seoul

RUN apt-get update && \
    apt-get install -y ca-certificates tzdata && \
    rm -rf /var/lib/apt/lists/*

COPY --from=builder /app/dist/Docker-2-Notion .

ARG BUILD_TIMESTAMP=NULL
ARG BUILD_NUMBER=NULL

LABEL build.date="${BUILD_TIMESTAMP}" \
      build.number="${BUILD_NUMBER}"

ENV LOG_LEVEL=INFO

VOLUME ["/app/logs", "/app/config", "/app/data"]

# The probe handles its own failure grace. The timeout includes bundle extraction.
HEALTHCHECK --interval=30s --timeout=15s --start-period=60s --retries=3 \
    CMD ["/app/Docker-2-Notion", "--healthcheck"]

CMD ["./Docker-2-Notion"]
