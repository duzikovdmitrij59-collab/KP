FROM python:3.12.16-slim-bookworm AS dependencies
COPY wheelhouse /wheels
COPY requirements.lock /requirements.lock
RUN pip install --no-cache-dir --no-index --find-links=/wheels --prefix=/install -r /requirements.lock

FROM python:3.12.16-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY --from=dependencies /install /usr/local
WORKDIR /app
COPY pattern /app/pattern
COPY tools /app/tools
RUN mkdir -p /data && chown 10001:10001 /data
USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "pattern.sd:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
