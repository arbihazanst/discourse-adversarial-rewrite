#!/usr/bin/env bash
# Safely replace the EmbeddingGemma2 SGLang container with a smaller KV-token pool.
# All old/new containers, images, models, bind mounts and caches are retained.
set -Eeuo pipefail

NAME='sglang-embeddinggemma2'
PORT='30003'
MODEL='google/embeddinggemma-2'
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP="${NAME}-before-memory-tune-${STAMP}"
FAILED="${NAME}-failed-memory-tune-${STAMP}"
SNAPSHOT="/var/tmp/${NAME}-inspect-${STAMP}.json"
PHASE='preflight'

if [[ "${EUID}" -ne 0 ]]; then
  echo 'Please run: sudo bash ./tune_embeddinggemma_gpu1_safe.sh' >&2
  exit 1
fi
for bin in docker jq curl nvidia-smi; do
  command -v "$bin" >/dev/null || { echo "Missing required command: $bin" >&2; exit 1; }
done

embedding_check() {
  curl --fail --silent --show-error --max-time 20 \
    -H 'Content-Type: application/json' \
    -d '{"model":"google/embeddinggemma-2","input":"GPU memory configuration check"}' \
    "http://127.0.0.1:${PORT}/v1/embeddings" \
    | jq -e '.data[0].embedding | type == "array" and length > 0' >/dev/null
}

rollback() {
  local rc=$?
  trap - ERR
  if [[ "$PHASE" == 'preflight' || "$PHASE" == 'done' ]]; then
    exit "$rc"
  fi
  echo "ERROR: update failed (exit ${rc}). Attempting non-destructive rollback..." >&2
  if ! docker container inspect "$BACKUP" >/dev/null 2>&1; then
    # Failure occurred before the original was renamed; don't rename it away.
    echo "Original container was not renamed. Preserving its existing name." >&2
    if docker container inspect "$NAME" >/dev/null 2>&1; then
      if [[ "$(docker inspect -f '{{.State.Running}}' "$NAME")" != 'true' ]]; then
        docker start "$NAME" || echo 'Unable to restart original; inspect Docker logs.' >&2
      fi
    fi
    exit "$rc"
  fi
  # Only a post-backup candidate should be renamed with the FAILED suffix.
  if docker container inspect "$NAME" >/dev/null 2>&1; then
    docker stop "$NAME" >/dev/null 2>&1 || true
    if docker container inspect "$FAILED" >/dev/null 2>&1; then
      echo "Rollback naming collision: $FAILED already exists. Manual recovery required." >&2
      exit "$rc"
    fi
    docker rename "$NAME" "$FAILED" || { echo "Failed to rename candidate. Manual recovery required." >&2; exit "$rc"; }
    echo "Failed new container kept as: $FAILED" >&2
  fi
  docker rename "$BACKUP" "$NAME" || { echo "Failed to restore original name. Manual recovery required." >&2; exit "$rc"; }
  docker start "$NAME" || { echo "Original container restored by name but did not start; check logs." >&2; exit "$rc"; }
  echo "Original container restored and restarted: $NAME" >&2
  exit "$rc"
}
trap rollback ERR

echo '== Read-only preflight =='
docker container inspect "$NAME" > "$SNAPSHOT"
[[ "$(docker inspect -f '{{.State.Running}}' "$NAME")" == 'true' ]] || { echo "Original $NAME is not running; refusing to replace." >&2; exit 1; }
# Check the exact known model/GPU/cache/port before making any change.
jq -e --arg name "$NAME" '
  .[0].Name == ("/" + $name) and
  .[0].HostConfig.NetworkMode == "bridge" and
  .[0].HostConfig.DeviceRequests[0].DeviceIDs == ["1"] and
  (.[0].Mounts | any(.Source == "/opt/sglang/hf-cache" and .Destination == "/root/.cache/huggingface")) and
  .[0].HostConfig.PortBindings["30000/tcp"][0].HostPort == "30003" and
  .[0].HostConfig.PortBindings["30000/tcp"][0].HostIp == "127.0.0.1" and
  .[0].HostConfig.RestartPolicy.Name == "no" and
  (.[0].Config.Cmd | index("google/embeddinggemma-2") != null)
' "$SNAPSHOT" >/dev/null || { echo "Configuration differs from the inspected service. Refusing changes. Snapshot: $SNAPSHOT" >&2; exit 1; }

if docker container inspect "$BACKUP" >/dev/null 2>&1 || docker container inspect "$FAILED" >/dev/null 2>&1; then
  echo 'Backup/failed-container name already exists; refusing changes.' >&2
  exit 1
fi
embedding_check || { echo "Embedding API baseline request failed; original container left untouched." >&2; exit 1; }
IMAGE_ID="$(jq -r '.[0].Image' "$SNAPSHOT")"
echo "Original image ID (pinned): $IMAGE_ID"
echo "Inspect snapshot: $SNAPSHOT"
echo "Backup name: $BACKUP"
echo 'Before tuning:'
nvidia-smi -i 1 --query-gpu=index,memory.total,memory.used,memory.free --format=csv

echo '== Stop original and preserve it as a named backup =='
PHASE='changing'
docker stop "$NAME"
docker rename "$NAME" "$BACKUP"

echo '== Start new EmbeddingGemma with reduced memory allocations =='
docker run -d \
  --name "$NAME" \
  --pull never \
  --network bridge \
  --restart no \
  --gpus '"device=1"' \
  --shm-size 8g \
  -p 127.0.0.1:30003:30000 \
  -v /opt/sglang/hf-cache:/root/.cache/huggingface \
  --entrypoint python3 \
  "$IMAGE_ID" \
  -m sglang.launch_server \
    --model-path "$MODEL" \
    --is-embedding \
    --host 0.0.0.0 \
    --port 30000 \
    --context-length 4096 \
    --mem-fraction-static 0.15 \
    --max-total-tokens 32768 \
    --max-running-requests 32

# Avoid treating Docker's detached-start success as proof of serving health.
echo '== Verify real embeddings API and container state =='
READY=0
for (( attempt=1; attempt<=100; attempt++ )); do
  if embedding_check; then
    READY=1
    break
  fi
  if [[ "$(docker inspect -f '{{.State.Running}}' "$NAME")" != 'true' ]]; then
    echo "New container exited during initialization (attempt ${attempt})." >&2
    docker logs --tail 80 "$NAME" >&2 || true
    false # Triggers rollback through ERR trap
  fi
  sleep 3
done
if [[ "$READY" -ne 1 ]]; then
  echo 'Embedding API did not become ready; see logs.' >&2
  docker logs --tail 80 "$NAME" >&2 || true
  false # Triggers rollback
fi
PHASE='done'
echo 'SUCCESS: Embedding API returned a real vector.'
echo "Original container retained as: $BACKUP"
echo "Snapshot retained as: $SNAPSHOT"
echo 'After tuning:'
nvidia-smi -i 1 --query-gpu=index,memory.total,memory.used,memory.free --format=csv
printf '\nNext check: curl -sS http://127.0.0.1:30003/health\n'
printf 'No containers, images, volumes, or model files were deleted.\n'
