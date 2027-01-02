FROM python:3.12-slim

RUN pip install --no-cache-dir uv

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

COPY . .

ENV PATH="/app/.venv/bin:$PATH"

# Shown in the app's status bar (see harvest/version.py); .git is not in the image.
ARG GIT_SHA=""
ARG GIT_DATE=""
ENV HARVEST_COMMIT=$GIT_SHA HARVEST_COMMIT_DATE=$GIT_DATE

# A build has no environment, and settings.py now refuses to start without a
# real DJANGO_SECRET_KEY. Hand collectstatic a throwaway one, scoped to this
# single command: it only walks the static files, never signs anything, and
# the value never reaches a running container.
RUN DJANGO_SECRET_KEY=build-time-collectstatic-only python manage.py collectstatic --noinput

EXPOSE 8000

# Threads: by default gunicorn serves one request at a time, and the inbox sweep
# fired on opening the app would hold up every tap until the mailbox answers.
CMD ["sh", "-c", "python manage.py migrate --noinput && gunicorn harvest.wsgi:application --bind 0.0.0.0:8000 --threads 4"]
