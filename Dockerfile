FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# запуск от uid 1000 (popa): файлы очереди остаются доступны для чтения и бэкапа
RUN useradd -u 1000 -m appuser && mkdir -p /app/orders/pending /app/orders/sent && chown -R appuser:appuser /app/orders
USER appuser

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]