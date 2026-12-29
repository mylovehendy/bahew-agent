# Stage 1: Build Refine Admin SPA (Node.js only exists during build, not in runtime image)
FROM node:20-alpine AS admin-builder

WORKDIR /web

COPY admin/package.json admin/package-lock.json ./
RUN npm ci --no-audit --no-fund

COPY admin/ ./
RUN npm run build

# Stage 2: Production Python Runtime (non-root, deps sourced strictly from pyproject.toml)
FROM python:3.15-slim-bookworm

ARG PIP_INDEX_URL=https://pypi.org/simple

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src

RUN groupadd -r saasagent && useradd -r -g saasagent -m saasagent

COPY pyproject.toml /app/
COPY alembic.ini /app/
COPY alembic /app/alembic
COPY src /app/src
COPY skills /app/skills
COPY --from=admin-builder /web/dist /app/admin/dist

RUN pip install --no-cache-dir --index-url "${PIP_INDEX_URL}" . \
    && chown -R saasagent:saasagent /app

USER saasagent

EXPOSE 8080

CMD ["uvicorn", "saas_agent.main:app", "--host", "0.0.0.0", "--port", "8080"]
