# Claude Code for the Assistant page: only its binary is taken from this stage
FROM node:22-slim AS claude
RUN npm install -g --no-fund --no-audit @anthropic-ai/claude-code && cp -L "$(readlink -f "$(command -v claude)")" /claude && /claude --version

FROM python:3.12-slim
COPY --from=claude /claude /usr/local/bin/claude
ARG AGENT_UID=1000
ARG AGENT_GID=1000
RUN apt-get update && apt-get install -y --no-install-recommends git bubblewrap openssh-client ripgrep nodejs iproute2 procps util-linux coreutils \
    && rm -rf /var/lib/apt/lists/* && pip install --no-cache-dir requests \
    && groupadd --gid ${AGENT_GID} agent && useradd --uid ${AGENT_UID} --gid agent --home-dir /home/agent --create-home agent \
    && mkdir -p /data /workspace /home/agent/.claude && chown agent:agent /data /workspace /home/agent /home/agent/.claude
WORKDIR /app
COPY dashboard.py agent.py queue.sh pending.py team.py cli-run.sh cli-chat.py remote-worker.py watchdog.py \
     make-review-task.py vibe-events.py vibe-quota.py phones.py assistant.py mcp_server.py ./
COPY static ./static
COPY keyring ./keyring
COPY skills ./skills
COPY model-limits.json cli-rules.md docker/entrypoint.sh ./
RUN chmod 755 /app/entrypoint.sh && chmod -R a+rX /app
USER agent
ENV HOME=/home/agent AGENT_DASH_HOST=0.0.0.0 AGENT_DATA=/data AGENT_WORKDIR=/workspace
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/', timeout=3)" || exit 1
ENTRYPOINT ["/app/entrypoint.sh"]
