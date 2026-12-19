FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    TZ=Asia/Seoul

WORKDIR /srv

COPY requirements.txt .
RUN apt-get update \
 && apt-get install -y --no-install-recommends libatomic1 fonts-noto-cjk tzdata tesseract-ocr tesseract-ocr-kor \
 && pip install -r requirements.txt \
 && playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/*

COPY app ./app

# 비root 사용자로 실행합니다. NAS 공유 폴더에 쓰기가 안 되면 compose에서
# user: "0:0" 으로 되돌리거나 폴더 권한을 이 사용자(uid 1000)에게 주세요.
RUN useradd --uid 1000 --create-home appuser \
 && mkdir -p /data /nas \
 && chown -R appuser:appuser /data /nas /srv /ms-playwright
# 루트로 시작해 /data 소유권만 정리한 뒤 entrypoint가 appuser로 강하합니다.
VOLUME ["/data"]

EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health').status==200 else 1)"

CMD ["python", "-m", "app.entrypoint"]
