FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd -u 10001 -m pattern
COPY --chown=10001:10001 pattern ./pattern
RUN mkdir /model-data && chown pattern:pattern /model-data
USER 10001:10001
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
CMD ["python", "-m", "uvicorn", "pattern.sd:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
