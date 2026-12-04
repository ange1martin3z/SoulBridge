FROM python:3.12-slim

WORKDIR /app
RUN mkdir -p /data && chmod 777 /data

COPY bridge.py /app/bridge.py

ENV PYTHONUNBUFFERED=1
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
  CMD python3 -c "import os, time; p=os.getenv('HEARTBEAT_FILE','/data/heartbeat'); assert time.time()-int(open(p).read()) < 1800"

CMD ["python3", "/app/bridge.py"]
