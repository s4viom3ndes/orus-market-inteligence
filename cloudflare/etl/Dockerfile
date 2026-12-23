# Contexto de build: etl/ (image_build_context no wrangler.jsonc).
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY . .
# O Worker escolhe o job por JOB e JOB_ARGS. O container roda um job e sai.
CMD ["sh", "-c", "exec python -m jobs.$JOB $JOB_ARGS"]
