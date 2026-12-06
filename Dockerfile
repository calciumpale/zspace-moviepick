FROM python:3.12-slim-bookworm

ARG APP_VERSION=0.5.0
LABEL org.opencontainers.image.title="极空间选片——直达影视" \
      org.opencontainers.image.version="${APP_VERSION}" \
      org.opencontainers.image.source="https://github.com/calciumpale/zspace-direct-pick"

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && mkdir -p /data /media/movies /media/tv
COPY *.py ./
COPY static ./static
COPY catalog ./catalog

EXPOSE 8080
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "1", "--threads", "12", "--timeout", "90", "app:create_app()"]
