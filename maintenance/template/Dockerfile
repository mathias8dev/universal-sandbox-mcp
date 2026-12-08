FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir 'mcp>=1.28,<2'
COPY app.py .
RUN useradd --uid 10001 --create-home mcpuser
USER 10001
EXPOSE 8000
CMD ["python", "app.py"]
