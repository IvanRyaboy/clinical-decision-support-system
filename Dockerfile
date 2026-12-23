FROM python:3.11-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends build-essential libpq-dev && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml ./
# CPU-сборка torch: из PyPI на Linux по умолчанию приезжает CUDA-вариант на несколько ГБ.
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu
RUN pip install --no-cache-dir -e ".[dev]"
COPY alembic.ini ./alembic.ini
COPY migrations ./migrations
COPY shared ./shared
COPY services ./services
ENV PYTHONPATH=/app
EXPOSE 8000
