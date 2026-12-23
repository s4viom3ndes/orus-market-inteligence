# Contexto de build: etl/ (image_build_context no wrangler.jsonc).
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY . .
# O Worker escolhe o job por JOB, JOB_ARGS e JOB_TIMEOUT. O container roda um job e
# sai. Trava 1: o timeout do Linux manda SIGTERM no prazo e SIGKILL 20 s depois.
CMD ["sh", "-c", "exec timeout -s TERM -k 20 ${JOB_TIMEOUT:-600} python -m jobs.$JOB $JOB_ARGS"]
