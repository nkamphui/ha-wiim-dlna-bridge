FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir 'aiohttp==3.14.5'
WORKDIR /app
COPY bridge.py upnp.py wake_silence.mp3 ./
ENV PYTHONUNBUFFERED=1
CMD ["python", "/app/bridge.py"]
