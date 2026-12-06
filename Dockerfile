FROM python:3.12-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client sshpass ca-certificates ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 kfarm && useradd --system --uid 10001 --gid 10001 --home-dir /tmp kfarm
COPY requirements.txt requirements-agent.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-agent.txt 'ansible-core==2.19.11'
COPY kfarm ./kfarm
COPY migrations ./migrations
COPY deploy ./deploy
USER kfarm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
CMD ["uvicorn", "kfarm.api:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
