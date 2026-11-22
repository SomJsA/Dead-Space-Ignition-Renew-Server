FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /opt/hleig
COPY run.py .
COPY hleig_private/ hleig_private/

RUN groupadd --gid 10001 hleig \
    && useradd --uid 10001 --gid hleig --no-create-home hleig \
    && install -d -o hleig -g hleig -m 0750 /var/lib/hleig
USER 10001:10001

ENTRYPOINT ["python", "run.py"]
