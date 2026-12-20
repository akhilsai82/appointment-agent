FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY scheduler scheduler
RUN useradd --system app
USER app

CMD ["uvicorn", "scheduler.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
