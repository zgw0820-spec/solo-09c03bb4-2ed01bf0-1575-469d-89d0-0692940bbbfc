# 共享镜像：通过构建参数选择启动哪个服务
FROM python:3.11-slim

ARG SERVICE_DIR
ENV SERVICE_DIR=${SERVICE_DIR} \
    PORT=8080 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY common /app/common
COPY ${SERVICE_DIR} /app/${SERVICE_DIR}

EXPOSE 8080 8081

CMD ["sh", "-c", "uvicorn ${SERVICE_DIR}.app:app --host 0.0.0.0 --port ${PORT}"]
