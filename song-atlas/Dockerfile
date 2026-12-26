FROM python:3.12-slim-bookworm
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates libgomp1 \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt ./
RUN pip install --no-cache-dir --no-compile --disable-pip-version-check --prefer-binary -r requirements.txt
COPY atlas_service.py ./
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
EXPOSE 8766
CMD ["uvicorn", "atlas_service:app", "--host", "0.0.0.0", "--port", "8766"]
