FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    PD_DATA_DIR=/data PORT=7860
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
# Load the OCR models once at build time so the first upload does not pay for it (and nothing is fetched at runtime).
RUN python -c "from rapidocr import RapidOCR; RapidOCR()"

COPY app ./app
COPY web ./web
COPY fixtures ./fixtures
COPY start.sh .
# Hugging Face Spaces runs the container as uid 1000.
RUN useradd -m -u 1000 user && mkdir -p /data && chown -R user /data && chmod +x start.sh
USER user

EXPOSE 7860
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:7860/api/health')"
CMD ["./start.sh"]
