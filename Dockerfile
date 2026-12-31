FROM python:3.13-slim@sha256:9d2e5553305c7c7b0097999bb17187c69b921ccd6bc9d40e4bb5ebe652c00285
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONUTF8=1 HOME=/tmp
COPY requirements.txt constraints.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt && python -m pip check
COPY appointment_bot ./appointment_bot
RUN chmod -R a+rX /app/appointment_bot && mkdir -p /app/data /app/secrets
USER 10001:10001
CMD ["python", "-m", "appointment_bot.main"]
