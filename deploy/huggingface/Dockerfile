# Hugging Face Space build. It runs the released tag from GitHub unchanged, so the demo is exactly the submitted code.
# Same steps as the repository's own Dockerfile; only the source comes from git. Set PD_DEMO_PASSWORD as a Space secret.
FROM python:3.13-slim

ARG REF=v1.1.1
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    PD_DATA_DIR=/data PORT=7860 PD_SECURE_COOKIES=1 PD_DEMO_FAULTS=1 PD_WORKER_THREADS=2
RUN apt-get update && apt-get install -y --no-install-recommends git libgomp1 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
RUN git clone --depth 1 --branch "$REF" https://github.com/hsinha2004/practice-desk.git . \
 && git log -1 --format="built from %H" && rm -rf .git \
 && pip install -r requirements.txt \
 && python -c "from rapidocr import RapidOCR; RapidOCR()"
RUN useradd -m -u 1000 user && mkdir -p /data && chown -R user /data && chmod +x start.sh
USER user

EXPOSE 7860
CMD ["./start.sh"]
