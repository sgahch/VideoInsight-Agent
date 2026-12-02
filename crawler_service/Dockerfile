FROM mcr.microsoft.com/playwright/python:v1.61.0-noble
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PLAYWRIGHT_BROWSERS_PATH=/ms-playwright MPLCONFIGDIR=/tmp/matplotlib XDG_CACHE_HOME=/tmp/cache COMMENT_CRAWLER_BILI_ENGINE=mediacrawler
WORKDIR /srv
COPY mediacrawler /opt/MediaCrawler
COPY crawler_service /srv/crawler_service
COPY app/__init__.py app/url_safety.py app/media_urls.py app/cookies.py /srv/app/
RUN pip install --no-cache-dir -r crawler_service/requirements.txt \
    && pip check \
    && python -m crawler_service.runtime --engine bilibili_api \
    && python -c "import pathlib,playwright,os; os.symlink(str(pathlib.Path(playwright.__file__).parent/'driver'/'node'),'/usr/local/bin/node')" \
    && groupadd -g 10001 videoinsight && useradd -u 10001 -g 10001 -M videoinsight \
    && mkdir /state && chown -R 10001:10001 /state /srv /opt/MediaCrawler
USER 10001:10001
EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 CMD python -c "import urllib.request; urllib.request.build_opener(urllib.request.ProxyHandler({})).open('http://127.0.0.1:8090/health', timeout=3).close()"
CMD ["uvicorn", "crawler_service.api:app", "--host", "0.0.0.0", "--port", "8090", "--workers", "1"]
