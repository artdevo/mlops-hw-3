FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 FASTEMBED_CACHE_PATH=/opt/fastembed
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Модели эмбеддингов из configs/*.yaml скачиваются при сборке (слой кэшируется, пока не меняются конфигурации).
COPY configs/ configs/
COPY scripts/prefetch_models.py scripts/prefetch_models.py
RUN python scripts/prefetch_models.py
COPY . .
