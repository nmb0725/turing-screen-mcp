FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY config ./config
COPY scripts ./scripts

RUN pip install --no-cache-dir -e .

EXPOSE 8765

CMD ["python", "scripts/run_preview.py", "--host", "0.0.0.0", "--web-port", "8765"]
