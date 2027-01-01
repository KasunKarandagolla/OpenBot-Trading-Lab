# Optional isolated compute image. Operator must qualify and pin built image ID.
# No build or pull is initiated by this package.
FROM python:3.12-slim
WORKDIR /app
COPY comp01_core.py c03_math.py c03_worker.py /app/
USER 65534:65534
ENTRYPOINT ["python", "-B", "/app/c03_worker.py"]
