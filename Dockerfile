# ==============================================================================
# Multi-Stage Production Dockerfile for ContractIQ Full-Stack Application
# Stage 1: Build React 19 + TypeScript + Vite Frontend
# Stage 2: Production Python 3.11 Backend Serving API & Built Static Assets
# ==============================================================================

# Stage 1: Frontend Build
FROM node:20-alpine AS frontend-builder
WORKDIR /build

COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci

COPY frontend/ ./
RUN npm run build

# Stage 2: Production Backend & Full-Stack Container
FROM python:3.11-slim

WORKDIR /app

# Install system dependencies (libgomp1 required by onnxruntime/rapidocr)
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    curl \
    libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Install python dependencies
# Install greenlet first explicitly to ensure it's compiled with build-essential available
COPY backend/requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir greenlet>=3.0.3 && \
    pip install --no-cache-dir -r requirements.txt

# Copy backend source and CUAD clause detection model artifacts
COPY backend/ /app/backend/
COPY models/ /app/models/

# Copy built frontend assets from Stage 1 into frontend dist
COPY --from=frontend-builder /build/dist /app/frontend/dist

# Create uploads directory
RUN mkdir -p /app/backend/uploads /app/uploads

ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=/app/backend
ENV PORT=10000
EXPOSE 10000

WORKDIR /app/backend
# Run FastAPI (Uvicorn) and one PostgreSQL indexing worker under one supervisor.
CMD ["python", "/app/backend/scripts/start_render_service.py"]

