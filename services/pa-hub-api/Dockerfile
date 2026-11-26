# Build context: solution/ (so the UI and the side's pg schema can be copied in)
#   docker build --platform linux/amd64 -f services/pa-hub-api/Dockerfile -t pa-hub-api .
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
COPY services/pa-hub-api/db.py services/pa-hub-api/agents.py services/pa-hub-api/ai_usage.py services/pa-hub-api/steps.py \
     services/pa-hub-api/lane_auto.py services/pa-hub-api/lane_sup.py services/pa-hub-api/lane_int.py \
     services/pa-hub-api/release.py services/pa-hub-api/controller.py services/pa-hub-api/metrics.py \
     services/pa-hub-api/admin.py services/pa-hub-api/demo.py services/pa-hub-api/app.py \
     services/pa-hub-api/triage.py services/pa-hub-api/facts.py services/pa-hub-api/review_view.py \
     services/pa-hub-api/fhir_pas.py services/pa-hub-api/ehr_mock.py services/pa-hub-api/contracts.py \
     services/pa-hub-api/intake.py services/pa-hub-api/docstore.py services/pa-hub-api/audit.py \
     services/pa-hub-api/chart_attach.py ./
COPY provider/pg/schema.sql ./schema.sql
COPY --from=ui /ui/dist ./static
ENV PORT=8080
EXPOSE 8080
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers"]
