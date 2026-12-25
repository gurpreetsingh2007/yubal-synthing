FROM mcr.microsoft.com/playwright/python:v1.51.0-noble
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt && python -m playwright install chromium
COPY atlas_service.py ./
ENV PYTHONUNBUFFERED=1
EXPOSE 8766
CMD ["uvicorn", "atlas_service:app", "--host", "0.0.0.0", "--port", "8766"]
