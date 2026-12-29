FROM python:3.12-slim
ARG AGENT_UID=1000
ARG AGENT_GID=1000
RUN apt-get update && apt-get install -y --no-install-recommends git bubblewrap openssh-client ripgrep nodejs iproute2 procps util-linux coreutils \
    && rm -rf /var/lib/apt/lists/* && pip install --no-cache-dir requests \
    && groupadd --gid ${AGENT_GID} agent && useradd --uid ${AGENT_UID} --gid agent --home-dir /home/agent --create-home agent \
    && mkdir -p /data /workspace && chown agent:agent /data /workspace /home/agent
WORKDIR /app
COPY dashboard.py agent.py queue.sh pending.py team.py cli-run.sh cli-chat.py remote-worker.py watchdog.py \
     make-review-task.py vibe-events.py vibe-quota.py phones.py ./
COPY static ./static
COPY keyring ./keyring
COPY model-limits.json cli-rules.md docker/entrypoint.sh ./
RUN chmod 755 /app/entrypoint.sh && chmod -R a+rX /app
USER agent
ENV HOME=/home/agent AGENT_DASH_HOST=0.0.0.0 AGENT_DATA=/data AGENT_WORKDIR=/workspace
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/', timeout=3)" || exit 1
ENTRYPOINT ["/app/entrypoint.sh"]
