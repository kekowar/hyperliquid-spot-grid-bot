FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

RUN useradd --create-home --shell /bin/sh botuser \
    && mkdir -p /app/data \
    && chown -R botuser:botuser /app

COPY --chown=botuser:botuser spot_grid_bot.py web_ui.py ./

USER botuser

EXPOSE 8787

CMD ["python3", "web_ui.py", "--host", "0.0.0.0", "--port", "8787", "--state-file", "/app/data/grid_state.json"]
