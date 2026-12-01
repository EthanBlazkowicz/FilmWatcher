FROM python:3.12-alpine

# tzdata keeps Asia/Shanghai correct on Alpine; the code also has a +08:00
# fallback for minimal images, but installing it is cleaner.
RUN apk add --no-cache tzdata

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

WORKDIR /app

COPY tpp_api.py tpp_showlist.py tpp_mobile.py notifier.py tpp_watcher.py web_server.py ./
COPY web ./web

EXPOSE 8787

# config.json and data/ are mounted by docker-compose.
CMD ["python", "-u", "web_server.py", "--config", "/app/config.json"]
