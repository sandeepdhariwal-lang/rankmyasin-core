FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app

RUN useradd --create-home --uid 10001 appuser
COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY app ./app
COPY sql ./sql
COPY scripts ./scripts
COPY start.sh .
RUN chmod +x start.sh && chown -R appuser /app
USER appuser

# SERVICE_ROLE = web | worker | beat (set per Railway service)
ENV SERVICE_ROLE=web PORT=8000
EXPOSE 8000
CMD ["./start.sh"]
