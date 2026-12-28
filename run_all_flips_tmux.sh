#!/usr/bin/env bash
# Classify every rewrite of the finished full run in tmux (LLM and GAN attacks, Clef and d3).
# Usage:  bash run_all_flips_tmux.sh [options of scripts/all_flips_pipeline.py, e.g. --attack llm]
# Check first, without sending anything:  python scripts/all_flips_pipeline.py --dry-run
# Watch:  tmux attach -t decision_all_flips          (detach: Ctrl+B then D)
# Running it again after a stop continues and retries saved errors.
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
session="decision_all_flips"

if [[ "${1:-}" == "--inside" ]]; then
  # Runs inside the tmux pane: keep a log, report the exit code, leave the shell open.
  python_bin="$2"; log="$3"; shift 3
  cd "$root"
  set +e
  PYTHONUNBUFFERED=1 "$python_bin" scripts/all_flips_pipeline.py "$@" 2>&1 | tee "$log"
  code=${PIPESTATUS[0]}
  echo; echo "Finished: exit $code ($(date)). Log: $log"
  exec bash
fi

command -v tmux >/dev/null || { echo "tmux is not installed (sudo dnf install tmux, or sudo apt install tmux)" >&2; exit 1; }
if tmux has-session -t "$session" 2>/dev/null; then
  echo "Session $session still exists. Watch it: tmux attach -t $session"
  echo "If the run inside has finished: tmux kill-session -t $session, then run this script again."
  exit 0
fi
mkdir -p "$root/logs"
log="$root/logs/all_flips_$(date +%Y%m%d_%H%M%S).log"
# Pin the interpreter of this shell (e.g. an active .venv); an already running tmux server would not inherit it.
python_bin="${PYTHON:-$(command -v python || command -v python3)}"
command="$(printf '%q ' bash "$root/run_all_flips_tmux.sh" --inside "$python_bin" "$log" "$@")"
tmux new-session -d -s "$session" -c "$root" "$command"
echo "Python: $python_bin"
echo "Running in tmux session $session"
echo "  Watch : tmux attach -t $session   (leave without stopping: Ctrl+B then D)"
echo "  Log   : $log"
