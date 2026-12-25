#!/usr/bin/env bash
# Full benchmark in tmux: all defenders (Clef + d3), all 3,000 rows, baseline + Gemma + GAN.
# Usage:  bash run_full_tmux.sh [main|experimenting] [--retry-errors]   (default: main)
#         --retry-errors also re-runs stages saved as ERROR (e.g. after a server outage).
# Watch:  tmux attach -t decision_full_<profile>          (detach: Ctrl+B then D)
# Running it again after a stop resumes; finished stages are skipped.
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

if [[ "${1:-}" == "--inside" ]]; then
  # Runs inside the tmux pane: keep a log, report the exit code, leave the shell open.
  launcher="$2"; log="$3"; retry="${4:-}"
  cd "$root"
  set +e
  PYTHONUNBUFFERED=1 bash "$launcher" --mode full --task all --model all $retry 2>&1 | tee "$log"
  code=${PIPESTATUS[0]}
  echo; echo "Selesai: exit $code ($(date)). Log: $log"
  exec bash
fi

profile="${1:-main}"
retry=""
case "${2:-}" in
  "") ;;
  --retry-errors) retry=--retry-errors ;;
  *) echo "Opsi kedua hanya boleh --retry-errors" >&2; exit 2 ;;
esac
case "$profile" in
  experimenting) launcher=experimenting/run_cli.sh ;;
  main) launcher=run_cli.sh ;;
  *) echo "Profil harus experimenting atau main" >&2; exit 2 ;;
esac
command -v tmux >/dev/null || { echo "tmux belum terpasang (sudo dnf install tmux, atau sudo apt install tmux)" >&2; exit 1; }
session="decision_full_$profile"
if tmux has-session -t "$session" 2>/dev/null; then
  echo "Sesi $session masih ada. Lihat: tmux attach -t $session"
  echo "Kalau run di dalamnya sudah berhenti (Selesai: exit ...): tmux kill-session -t $session, lalu jalankan script ini lagi."
  exit 0
fi
mkdir -p "$root/logs"
log="$root/logs/full_${profile}_$(date +%Y%m%d_%H%M%S).log"
# Pin the interpreter of this shell (e.g. an active .venv); an already running tmux server would not inherit it.
python_bin="${PYTHON:-$(command -v python || command -v python3)}"
tmux new-session -d -s "$session" -c "$root" "PYTHON='$python_bin' EXPERIMENT_PYTHON='$python_bin' bash '$root/run_full_tmux.sh' --inside '$launcher' '$log' '$retry'"
echo "Python: $python_bin"
echo "Berjalan di tmux sesi $session"
echo "  Lihat progres : tmux attach -t $session   (keluar tanpa menghentikan: Ctrl+B lalu D)"
echo "  Log           : $log"
