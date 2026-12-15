FROM python:3.13-slim-bullseye

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
RUN groupadd --gid 10001 videoinsight \
    && useradd --uid 10001 --gid videoinsight --no-create-home videoinsight
ARG INSTALL_OFFLINE_ASR=0
COPY requirements.txt requirements-asr.txt requirements-offline.txt constraints-security.txt ./
RUN python -m pip install --upgrade "pip>=26.2" \
    && python -m pip install -r requirements-asr.txt
RUN if [ "$INSTALL_OFFLINE_ASR" = "1" ]; then python -m pip install -r requirements-offline.txt; fi
RUN python -c "import imageio_ffmpeg, os; os.symlink(imageio_ffmpeg.get_ffmpeg_exe(), '/usr/local/bin/ffmpeg')"
COPY app ./app
COPY crawler_service/__init__.py crawler_service/credentials.py crawler_service/exports.py crawler_service/manual_verification.py ./crawler_service/
COPY local_helper ./local_helper
COPY web ./web
COPY tools/videoinsight_cli.py tools/videoinsight_mcp_stdio.py ./tools/
COPY skills/videoinsight/SKILL.md ./skills/videoinsight/
COPY THIRD_PARTY_NOTICES.md ./
RUN mkdir -p data media && chown -R videoinsight:videoinsight /app
USER videoinsight
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-proxy-headers"]
