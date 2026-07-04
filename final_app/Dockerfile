# Works on Hugging Face Spaces (port 7860) and Render/Fly (PORT env) alike.
FROM python:3.12-slim

WORKDIR /code
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# Non-root user (required by HF Spaces best practice)
RUN useradd -m appuser
USER appuser

EXPOSE 7860
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-7860}"]
