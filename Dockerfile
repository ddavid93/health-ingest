FROM python:3.12-alpine
WORKDIR /app
COPY app.py /app/app.py
ENV PORT=8790 DB_PATH=/data/health.db PYTHONUNBUFFERED=1
RUN mkdir -p /data
EXPOSE 8790
CMD ["python", "/app/app.py"]
