# Sona Web + API 生产容器镜像（含 77 万词 ECDICT 离线库与演练样音）
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LECTURELENS_HOST=0.0.0.0 \
    LECTURELENS_DB_PATH=/app/storage/lecturelens.db

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY lecturelens /app/lecturelens
COPY web /app/web
COPY data/ecdict.db /app/data/ecdict.db
COPY data/demo /app/data/demo
COPY data/slides /app/data/slides

RUN mkdir -p /app/storage

EXPOSE 8765
CMD ["python", "-m", "lecturelens.server"]
