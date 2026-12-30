# agent-dashboard

[Italiano](README.it.md)

A small, dependency-light set-up to run **many cheap LLMs as tool-using agents** on a
queue of Markdown tasks, keep them honest, and watch them work from a browser.

![A task: the agent's steps, its answer, the review](docs/img/task.webp)

![A phone: state, reboot, card and readings](docs/img/phone.webp)

*Sample data; the page is in Italian.*

- `agent.py`: runs one task with any OpenAI-compatible chat API. The model gets five
  tools: `list_dir`, `read_file`, `grep`, `write_file` (only inside the data folder)
  and `run` (a shell command in a read-only bubblewrap sandbox without network).
- `queue.sh`: runs every task not yet done, N at a time, and starts the dashboard.
- `dashboard.py`: one web page (desktop and phone) with the task list, each task's
  "conversation" (model turns, tool calls, the runner's nudges, the review), its
  reports, and a box to send a correction or create a new task.
- `redev.py`: optional, the only process that touches phones on a USB bench: state,
  card and read-only readings, shown in the page. Agents never see the USB devices.
- `mcp_server.py` and `skills/agent-dashboard`: let Claude Code (here or on another computer) see
  tasks and phones and give work to the agents. The Assistant page uses them too.
- `keyring/`: one place for API keys (`~/.config/agent-keys/keys.json`, mode 600).

## What keeps the agents honest

- **Provenance check**: every value in a report (addresses, `file:line`, hex) must
  appear in some tool output of that run; otherwise the model is told to re-read or
  write "not verified".
- **Review by a better model**: when a task ends, a model ranked above the one that
  did most of the steps (`model-limits.json` → `prefer`) re-checks the report against
  the sources and writes `review/<task>.md` with `VERDETTO: OK / CORRETTO / SCARTATO`.
  If the worker was already the best model, the review is left for a human (or a
  stronger assistant) as `review/<task>.claude.md`.
- **Token budget**: a shared ledger keeps all agents together under a tokens-per-minute
  cap (`AGENT_TPM_LIMIT`) and each model under its own limits (learned from 429s).

## Install on Proxmox, one command

On the Proxmox host, as root:

```bash
curl -fsSL https://raw.githubusercontent.com/luvingiane/agent-dashboard/main/lxc.sh | bash -s -- --gateway https://your-gateway/v1
```

It makes a new Debian 13 LXC with the dashboard, the queue and the agents, and leaves the existing ones alone. The LXC is closed:
unprivileged, no root password, SSH off, random PIN, automatic updates. Your network reaches port 8765 only; the agents reach the
Internet and the gateway, not your home network. `--telefoni` also gives it the USB phones. The options are at the top of `lxc.sh`.

## Quick start

```bash
export AGENT_API_URL=http://127.0.0.1:8080/v1/chat/completions   # your gateway
python3 -c 'from keyring import keyring; keyring.set_key("llm", "YOUR-KEY")'
export AGENT_WORKDIR=~/my-project AGENT_DATA=~/my-project/agents
mkdir -p $AGENT_DATA/tasks
cat > $AGENT_DATA/tasks/01-first.md <<'EOF'
# Task 1 — list the TODOs, max 10 steps
Write `~/my-project/agents/todo-01.md`: every TODO in ~/my-project with file:line.
EOF
bash queue.sh 2          # 2 agents at a time; dashboard on http://127.0.0.1:8765
```

Optional `AGENT_PROMPT` (or `$AGENT_DATA/prompt.md`): project notes added to the system
prompt (sources, rules, what not to touch).

## Files in the data folder

| Path | What |
|------|------|
| `tasks/NN-name.md` | one task per file (the number is the task id) |
| `STATO.md` | `FATTO NN` lines: tasks done |
| `logs/NN-name.jsonl` | the runner's log: one line per step (time, model, tokens, message, tool call) |
| `logs/NN-name.out` | stdout/stderr of the run |
| `review/` | reviews |
| `logs/tokens.ledger` | shared token budget |

## Requirements

Python 3.10+, `requests`, `bubblewrap` (`bwrap`) and `ripgrep` (`rg`) for the tools.
Linux.

## License

GPL-3.0: `LICENSE`.
