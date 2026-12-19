FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py x_post_ytdlp.py ./
ARG RELAY_UID=1000
RUN useradd --uid "$RELAY_UID" --create-home relay
USER relay
CMD ["python", "-u", "bot.py"]
