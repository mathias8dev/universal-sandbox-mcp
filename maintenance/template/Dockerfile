FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN apt-get update && apt-get install -y --no-install-recommends restic \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -r requirements.txt
COPY app.py .
RUN useradd --uid 10001 --create-home mcpuser && install -d -m 0700 -o 10001 /data
USER 10001
EXPOSE 8000
CMD ["python", "app.py"]
