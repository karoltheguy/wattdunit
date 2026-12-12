FROM docker.io/library/python:3.14-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends hdparm \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY wattdunit wattdunit
ENV PYTHONUNBUFFERED=1 \
    WATTDUNIT_CONFIG=/config.toml \
    WATTDUNIT_SYS=/host/sys \
    WATTDUNIT_DEV=/host/dev
ENTRYPOINT ["python", "-m", "wattdunit"]
CMD ["run"]
