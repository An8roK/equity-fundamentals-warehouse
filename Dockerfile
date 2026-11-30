# Dual-Use Lean Cloud Run Container (512Mi RAM target)
# 1. Cloud Run Service (default CMD): launches Streamlit Research Workbench on ${PORT:-8080}
# 2. Cloud Run Job (weekly refresh): override entrypoint/command with:
#      --command python --args -m,src.etl_pipeline

FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    GCP_PROJECT_ID=an8rok-labs \
    BQ_LOCATION=US

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py ./
COPY src/ ./src/
COPY config/ ./config/
COPY sql/ ./sql/

EXPOSE 8080

CMD ["sh", "-c", "exec streamlit run main.py --server.port=${PORT:-8080} --server.address=0.0.0.0 --server.headless=true --browser.gatherUsageStats=false"]
