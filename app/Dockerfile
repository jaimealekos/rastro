# Imagen de Rastro. Datos en /srv/app/data (volumen).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv/app

RUN apt-get update && apt-get install -y --no-install-recommends openssh-client \
  && rm -rf /var/lib/apt/lists/* \
  && useradd --uid 1000 --create-home rastro

COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir .

COPY deploy/entrypoint.sh /usr/local/bin/rastro-entrypoint
RUN chmod 755 /usr/local/bin/rastro-entrypoint

EXPOSE 8079
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8079/healthz', timeout=4)"
ENTRYPOINT ["rastro-entrypoint"]
CMD ["rastro", "run", "--host", "0.0.0.0", "--port", "8079"]
