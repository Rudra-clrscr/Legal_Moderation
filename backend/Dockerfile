# BONC Legal API, CPU-only (Linux server). Built by deploy/docker-compose.yml; by hand:
#   docker build -t bonc-legal backend
FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/home/app/.cache/huggingface

# LibreOffice converts .doc/.docx to PDF; libglib/libgl are runtime libraries for OpenCV.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libreoffice-writer-nogui fonts-dejavu-core fonts-liberation libglib2.0-0 libgl1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# CPU-only PyTorch first, then pin it, so marker-pdf can't pull the multi-GB CUDA build.
RUN pip install torch --index-url https://download.pytorch.org/whl/cpu \
    && pip freeze | grep -i '^torch==' > /tmp/torch-constraint.txt

COPY requirements.txt requirements-ocr.txt ./
RUN pip install -c /tmp/torch-constraint.txt -r requirements.txt -r requirements-ocr.txt

# Dependencies ask for OpenCV under different names (opencv-python, -headless, -contrib). They all
# install into the same cv2/ folder, and two of them together can leave it broken ("module 'cv2' has
# no attribute 'CascadeClassifier'", seen on the server). Keep only the headless build, reinstall it
# cleanly, and fail the build if the face detector used for resume photos can't load.
RUN pip uninstall -y opencv-python opencv-contrib-python opencv-contrib-python-headless \
    && pip install --no-deps --force-reinstall "$(pip freeze | grep -i '^opencv-python-headless==')" \
    && python -c "import cv2; assert not cv2.CascadeClassifier(cv2.data.haarcascades + 'haarcascade_frontalface_default.xml').empty(), 'OpenCV face detector missing'"

RUN useradd --create-home --uid 1000 app \
    && mkdir -p /app/data /home/app/.cache \
    && chown -R app:app /app/data /home/app/.cache
COPY --chown=app:app app ./app

USER app
EXPOSE 8080
# One worker: the models live in this process, so more workers would load them again.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers", "--forwarded-allow-ips", "*", "--timeout-keep-alive", "75"]
