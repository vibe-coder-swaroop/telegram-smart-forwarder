FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# The old "typing" backport pin is not needed (and unwanted) on Python 3.12.
COPY requirements.txt .
RUN sed '/^typing/d' requirements.txt > /tmp/requirements.txt \
    && pip install -r /tmp/requirements.txt \
    && (pip install cryptg || echo "cryptg not available - continuing without the speed-up")

COPY main.py run.py rules.example.json docker-entrypoint.sh ./
COPY source ./source
# sed strips Windows CRLF line endings if git converted the script on checkout
RUN sed -i 's/\r$//' docker-entrypoint.sh && chmod +x docker-entrypoint.sh && mkdir -p /app/data && chmod 777 /app/data

# All state lives in /app/data (resources/, sessions/, media/): mount it as a volume.
WORKDIR /app/data
VOLUME ["/app/data"]

ENTRYPOINT ["sh", "/app/docker-entrypoint.sh"]
CMD ["run"]
