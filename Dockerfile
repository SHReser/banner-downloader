FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    BANNER_BOT_STATE_DIR=/data \
    BANNER_BOT_HEALTH_PATH=/data/health.json

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN python -m pip install --no-cache-dir --disable-pip-version-check -r /app/requirements.txt

COPY bot.py downloader.py task_queue.py access_requests.py chat_applications.py admin_requests.py /app/
COPY upload_parts.py identity_directory.py message_ui.py message_cards.py /app/
COPY document_delivery.py bundle_message.py rich_delivery.py inline_protocol.py /app/
COPY runtime_support.py progress_view.py usage_history.py healthcheck.py /app/

RUN groupadd --gid 1000 bannerbot \
    && useradd --uid 1000 --gid 1000 --create-home --no-log-init bannerbot \
    && mkdir -p /data /run/secrets \
    && chown -R 1000:1000 /data /run/secrets /app

USER 1000:1000
ENTRYPOINT ["python", "-u", "/app/bot.py"]
