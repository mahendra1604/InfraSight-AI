# The hosted InfraSight website + API (no AI on board: AI_WORKER=remote, the laptop runs app.worker).
# Built for a 512 MB / 0.1 CPU free instance: printable pages are printed by the user's browser.
FROM node:22-slim AS frontend
WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend ./
RUN npm run build

FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=Asia/Kolkata \
    AI_WORKER=remote FILE_STORE=db DEMO_MODE=false OCR_ENABLED=false MATCHER_BACKEND=lexical \
    STATIC_DIR=/workspace/frontend/dist MODEL_DIR=/workspace/ml/models
RUN apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/*
WORKDIR /workspace
COPY backend/requirements-server.txt ./backend/requirements-server.txt
RUN pip install --no-cache-dir -r backend/requirements-server.txt
COPY backend/app ./backend/app
COPY data/samples/schedule.csv data/samples/schedule_extended.csv ./data/samples/
COPY --from=frontend /app/frontend/dist ./frontend/dist
WORKDIR /workspace/backend
# Train the delay model once at build time, so the small instance never has to.
RUN python -c "from app import prediction; prediction.train()"
EXPOSE 8000
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*'"]
