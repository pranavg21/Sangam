FROM python:3.14.10-slim-bookworm@sha256:e60ad028afdcdd14772a3d46decf0eaf616720f9102aeb4397a2045ff6718c3d AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.txt ./
RUN --mount=type=secret,id=pip_ca \
    if test -f /run/secrets/pip_ca; then export PIP_CERT=/run/secrets/pip_ca; fi; \
    python -m pip install --require-hashes --only-binary=:all: --no-cache-dir -r requirements.txt && python -m pip check
RUN --mount=type=bind,source=.,target=/src \
    groupadd --system --gid 10001 app && useradd --system --no-create-home --uid 10001 --gid 10001 app && \
    mkdir /demo-owner /demo-worker && chown app:app /demo-owner /demo-worker && \
    cp -r /src/manage.py /src/desk /src/sangam /src/static /src/templates /src/tools /src/ops ./ && chgrp -R app /app && chmod -R g+rX /app && \
    SANGAM_MODE=production SANGAM_ORIGIN=https://build.invalid DJANGO_SECRET_KEY="$(python -c 'import secrets;print(secrets.token_urlsafe(64))')" \
    DATABASE_URL='postgresql://build@build.invalid/build?sslmode=verify-full' python manage.py collectstatic --noinput --verbosity 0
USER 10001:10001
EXPOSE 3000

FROM base AS demo
ENV SANGAM_MODE=demo
CMD ["python","-m","tools.demo_boot","web"]

FROM base AS runtime
ENV SANGAM_MODE=production
CMD ["gunicorn","sangam.wsgi:application","--no-control-socket","--bind","0.0.0.0:3000","--workers","2","--threads","3","--keep-alive","75","--timeout","60","--graceful-timeout","35","--worker-tmp-dir","/dev/shm","--max-requests","1500","--max-requests-jitter","150"]
