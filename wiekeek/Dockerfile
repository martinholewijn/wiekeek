FROM python:3.12-alpine
ENV CONFIG_MAP=/data POORT=8099 ALLEEN_IP=172.30.32.2 PYTHONUNBUFFERED=1
COPY app.py index.html /app/
CMD ["python", "/app/app.py"]
