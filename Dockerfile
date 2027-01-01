FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app HOME=/tmp
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY meshboard ./meshboard
# Settings, database and knowledge pages live here, outside the image
WORKDIR /data
USER 1000:1000
CMD ["python", "-m", "meshboard", "run"]
