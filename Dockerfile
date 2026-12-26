FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    WEB_PORT=8890

# 安裝 ffmpeg 與基本字型（供拼圖編號使用）
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY common.py 1_extract.py 2_ocr_vlm.py 2b_audio_check.py 2c_color_detect.py 3_translate.py 4_export_srt.py run.py web_ui.py editor_page.py config.example.yaml ./

RUN mkdir -p /app/work && cp -n config.example.yaml config.yaml || true

EXPOSE 8890

CMD ["python", "web_ui.py"]
