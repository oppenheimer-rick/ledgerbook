FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LEDGER_HOST=0.0.0.0 \
    # PORT is injected by the host (Render sets it); hosted.py defaults to 8100 locally.
    LEDGER_DB=/app/data/ledger.sqlite3 \
    LEDGER_SEED_DEMO=1 \
    LEDGER_DEMO=0

WORKDIR /app

COPY business/requirements.txt /app/business/requirements.txt
RUN pip install --no-cache-dir -r /app/business/requirements.txt

# business.agent imports the shared GenericAgentLoop (core.agent), whose
# import chain needs core/, tools/, ui/, memory.py, providers.py, web_search.py.
COPY business /app/business
COPY core /app/core
COPY tools /app/tools
COPY ui /app/ui
COPY memory.py providers.py web_search.py /app/
RUN mkdir -p /app/data

EXPOSE 8100

CMD ["python", "-m", "business.hosted"]
