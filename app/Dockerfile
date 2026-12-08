FROM python:3.12-slim

WORKDIR /srv
COPY app/requirements.txt /srv/app/requirements.txt
RUN pip install --no-cache-dir -r /srv/app/requirements.txt

COPY app /srv/app
COPY tools /srv/tools

ENV TAPES_ROOT=/data/tapes \
    PORT=5000
EXPOSE 5000

# web 默认命令；seed 服务在 compose 中覆盖 command
CMD ["python", "/srv/app/app.py"]
