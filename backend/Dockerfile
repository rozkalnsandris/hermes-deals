FROM python:3.13.14-slim-bookworm@sha256:9d7f287598e1a5a978c015ee176d8216435aaf335ed69ac3c38dd1bbb10e8d64

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY locks/runtime-py313.txt ./locks/runtime-py313.txt
RUN python -m pip install \
        --no-cache-dir \
        --require-hashes \
        --only-binary=:all: \
        -r locks/runtime-py313.txt \
    && python -m pip check

COPY alembic.ini ./
COPY alembic ./alembic
COPY app ./app

# Local build contexts preserve source permission metadata. Normalize the
# final runtime tree to exact modes so non-root collectors can read and
# traverse it and the image is independent of source umask.
RUN find /app/app /app/alembic -type d -exec chmod 0755 {} + \
    && find /app/app /app/alembic -type f -exec chmod 0644 {} + \
    && chmod 0644 /app/alembic.ini

EXPOSE 8000
CMD ["uvicorn", "app.runtime:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
