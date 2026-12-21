FROM alpine:3.20
LABEL org.opencontainers.image.source="https://github.com/joey-90/chimeleon" \
      org.opencontainers.image.description="Chimeleon: change the ring sound and idle screen on a UniFi G4 Doorbell Pro" \
      org.opencontainers.image.licenses="GPL-3.0"
# Core: Python, Flask, SSH, audio conversion, timezone data
RUN apk add --no-cache python3 py3-flask py3-paramiko ffmpeg tzdata
# Optional extras. If a package is unavailable the app still works: it falls back to
# Flask's built-in server and leaves MQTT / Home Assistant discovery switched off.
RUN apk add --no-cache py3-waitress || echo "waitress not available: using Flask's built-in server"
RUN apk add --no-cache py3-paho-mqtt || echo "paho-mqtt not available: MQTT disabled"
WORKDIR /app
COPY doorbell.py audio.py images.py engine.py mqtt_bridge.py main.py /app/
ENV DATA_DIR=/data PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8099
HEALTHCHECK --interval=60s --timeout=5s CMD wget -qO /dev/null http://127.0.0.1:8099/logo.svg || exit 1
CMD ["python3", "/app/main.py"]
