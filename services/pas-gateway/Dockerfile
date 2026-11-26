# Build context: solution/ (or a local mirror of it with the same layout)
#   docker build --platform linux/amd64 -f services/pas-gateway/Dockerfile -t pas-gateway .
# Pinned like services/pa-hub-api/Dockerfile: same Python deps (requirements.lock), same UI bundle.
FROM node:22.12.0-slim AS ui
WORKDIR /ui
COPY ui/package.json ui/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY ui/ ./
RUN npm run build

FROM python:3.12.8-slim
WORKDIR /app
COPY services/pa-hub-api/requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock
COPY services/pas-gateway/db.py services/pas-gateway/agents.py services/pas-gateway/ai_usage.py services/pas-gateway/audit.py \
     services/pas-gateway/facts.py services/pas-gateway/steps.py services/pas-gateway/triage.py \
     services/pas-gateway/lane_auto.py services/pas-gateway/lane_nurse.py services/pas-gateway/lane_md.py \
     services/pas-gateway/determination.py services/pas-gateway/notice.py services/pas-gateway/controller.py \
     services/pas-gateway/metrics.py services/pas-gateway/demo.py services/pas-gateway/app.py ./
COPY payer/pg/schema.sql ./schema.sql
COPY --from=ui /ui/dist ./static
ENV PORT=8080
EXPOSE 8080
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers"]
