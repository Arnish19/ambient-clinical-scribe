FROM python:3.14.10-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/home/scribe/.cache/huggingface

WORKDIR /srv/scribe
COPY requirements.lock ./
RUN python -m pip install --no-cache-dir --only-binary=:all: --require-hashes -r requirements.lock \
    && python -m pip check \
    && useradd --create-home --uid 10001 scribe \
    && mkdir -p uploads logs app/data "$HF_HOME" \
    && chown -R scribe:scribe uploads logs /home/scribe

COPY app/ app/
COPY frontend/ frontend/
USER scribe
