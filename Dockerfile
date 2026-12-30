# One container running both Portage processes, for hosts that give a single
# public port (e.g. a free Render web service):
#   - the Go planner ("gate") on 127.0.0.1:8080, never exposed;
#   - Django under gunicorn on $PORT.
# start.sh supervises both. docker-compose.yml keeps using gate/Dockerfile and
# web/Dockerfile as separate services.

FROM golang:1.23-alpine AS gate
WORKDIR /src
COPY gate/go.mod ./
COPY gate/cmd ./cmd
COPY gate/internal ./internal
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/portage-gate ./cmd/gate

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app

COPY web/requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt

COPY --from=gate /out/portage-gate /usr/local/bin/portage-gate
COPY web /app
COPY start.sh /usr/local/bin/portage-start
# Collect the admin's static files for WhiteNoise. DJANGO_DEBUG=1 only for this
# build step, so the production checks in settings.py don't need secrets here.
RUN chmod 0755 /usr/local/bin/portage-start \
    && DJANGO_DEBUG=1 python manage.py collectstatic --noinput \
    && useradd --system --uid 10001 --no-create-home --home-dir /app portage \
    && mkdir /var/lib/portage && chown portage /var/lib/portage

USER portage
ENV PORT=8000 \
    GATE_PORT=8080 \
    GATE_URL=http://127.0.0.1:8080 \
    DJANGO_DEBUG=0 \
    SQLITE_PATH=/var/lib/portage/db.sqlite3
# gunicorn 27 opens a control socket under $XDG_RUNTIME_DIR, else $HOME/.gunicorn;
# HOME is /app, which the portage user can't write, so point it at /tmp.
ENV XDG_RUNTIME_DIR=/tmp
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health/ready' % os.environ.get('PORT','8000'), timeout=4)"
CMD ["portage-start"]
