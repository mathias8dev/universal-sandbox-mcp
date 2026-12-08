ARG RUNNER_BASE=ubuntu:24.04
FROM ${RUNNER_BASE}
ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1 LANG=C.UTF-8
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-pip python3-venv python3-dev git curl wget ca-certificates \
    bash tmux build-essential cmake pkg-config ffmpeg zip unzip jq procps iproute2 \
    default-jdk-headless nodejs npm nano less && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv /opt/runner-venv && /opt/runner-venv/bin/pip install --no-cache-dir 'fastapi>=0.115,<1' 'uvicorn>=0.34,<1' && \
    python3 -m venv /opt/sandbox-venv
ENV PATH=/opt/sandbox-venv/bin:$PATH
WORKDIR /opt/runner
COPY core.py app.py ./
WORKDIR /workspace
EXPOSE 8001
CMD ["/opt/runner-venv/bin/uvicorn", "app:app", "--app-dir", "/opt/runner", "--host", "0.0.0.0", "--port", "8001", "--workers", "1"]
