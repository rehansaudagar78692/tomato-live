FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv/app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --create-home tomato
COPY --chown=tomato:tomato . .
USER tomato
CMD ["uvicorn","app.main:app","--host","0.0.0.0","--port","8000"]

FROM base AS tests
USER root
RUN pip install --no-cache-dir -r requirements-dev.txt
USER tomato
CMD ["python","-m","pytest","-q","-p","no:cacheprovider"]

FROM base AS production
