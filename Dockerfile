# AIVA backend API (FastAPI + embedding_service + llm_service)
FROM python:3.12-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

COPY requirements.txt ./
COPY backend/requirements.txt ./backend-requirements.txt
COPY embedding_service/requirements.txt ./embedding-requirements.txt
RUN pip install --upgrade pip \
    && pip install -r backend-requirements.txt -r requirements.txt -r embedding-requirements.txt \
    && pip install email-validator

COPY llm_service/ ./llm_service/
RUN pip install "./llm_service[openai]"

# Document intelligence (optional). With the default WITH_DOC_INTEL=0 nothing is installed.
# --build-arg WITH_DOC_INTEL=1 adds:
# - PaddleOCR, the default OCR engine (DOC_INTEL_OCR_ENGINE=paddleocr), with its system
#   libraries and the models of PADDLE_OCR_LANGUAGES. The models are downloaded here, at build
#   time, into PADDLE_PDX_CACHE_HOME; at run time nothing is downloaded and PaddleX's
#   model-hoster check is off;
# - Tesseract OCR with Arabic and English data, the alternative engine;
# - the proprietary document-extractor wheel from wheels/, pinned by version and SHA-256 in
#   wheels/document-extractor.lock.txt and never looked up in a package index;
# - its runtime dependencies;
# - crm-document-ingestion from this repository (the SharePoint sync), with --no-deps: its
#   dependencies are installed above and by backend/requirements.txt.
# Put document_extractor-1.0.0-py3-none-any.whl, the build of document-extractor commit 6c1040a
# named in wheels/document-extractor.lock.txt, in wheels/ before building.
ARG WITH_DOC_INTEL=0
# The OCR languages whose PaddleOCR models are installed: keep in step with DOC_INTEL_OCR_LANGUAGES.
ARG PADDLE_OCR_LANGUAGES=ara,eng
ENV PADDLE_PDX_CACHE_HOME=/opt/paddlex \
    PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=True
COPY wheels/ /tmp/wheels/
COPY crm-document-ingestion/ /tmp/crm-document-ingestion/
COPY backend/requirements-docintel.txt ./docintel-requirements.txt
RUN if [ "$WITH_DOC_INTEL" = "1" ]; then \
        apt-get update \
        && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-ara tesseract-ocr-eng \
           libgomp1 libgl1 libglib2.0-0 \
        && rm -rf /var/lib/apt/lists/* \
        && pip install --no-index --no-deps --find-links /tmp/wheels --require-hashes -r /tmp/wheels/document-extractor.lock.txt \
        && pip install -r docintel-requirements.txt \
        && pip install --no-deps /tmp/crm-document-ingestion \
        && PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=False python -c 'import os; from document_extractor.ocr.paddle import DET_MODEL, rec_models_for; from paddleocr import TextDetection, TextRecognition; main, extra = rec_models_for([x.strip() for x in os.environ["PADDLE_OCR_LANGUAGES"].split(",") if x.strip()]); TextDetection(model_name=DET_MODEL); [TextRecognition(model_name=m) for m in (main, extra) if m]' \
        && ls "$PADDLE_PDX_CACHE_HOME/official_models"; \
    fi \
    && rm -rf /tmp/wheels /tmp/crm-document-ingestion

COPY backend/ ./backend/
COPY embedding_service/ ./embedding_service/
COPY zoho_auth/ ./zoho_auth/

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"

CMD ["python", "-m", "backend.main"]
