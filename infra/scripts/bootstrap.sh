#!/bin/sh
set -eu

retry() {
  attempts=0
  until "$@"; do
    attempts=$((attempts + 1))
    if [ "$attempts" -ge 60 ]; then
      echo "Bootstrap command failed after 60 attempts." >&2
      return 1
    fi
    sleep 10
  done
}

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq ca-certificates curl
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
printf 'deb [arch=%s signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu jammy stable\n' "$(dpkg --print-architecture)" > /etc/apt/sources.list.d/docker.list
apt-get update -qq
apt-get install -y -qq docker-ce docker-ce-cli containerd.io
curl -fsSL https://aka.ms/InstallAzureCLIDeb -o /tmp/install-azure-cli.sh
bash /tmp/install-azure-cli.sh

retry az login --identity --output none
retry az acr login --name crunitalkunstructuredfc843a7d
IMAGE='crunitalkunstructuredfc843a7d.azurecr.io/unstructured@sha256:4887546c8a1e1198b1137e28cb1bec1131f1f6f497a696bc291513ec6d5b39ed'
PREVIOUS_IMAGE='crunitalkunstructuredfc843a7d.azurecr.io/unstructured@sha256:1866652cfae514e3bbc2ef5b85fb9d61327611c9356f3e1778830449c8d88835'
retry docker pull "$IMAGE"

start_api() {
  docker run -d --name unstructured-api --restart unless-stopped --pull never \
    --memory 12g --cpus 3 --pids-limit 512 --cap-drop ALL \
    --security-opt no-new-privileges -p 127.0.0.1:8000:8000 \
    -e UNITALK_API_HOST=0.0.0.0 -e DO_NOT_TRACK=1 "$IMAGE"
}

rollout_started=0
rollback() {
  result=$?
  trap - EXIT
  if [ "$result" -ne 0 ] && [ "$rollout_started" -eq 1 ]; then
    echo "Rollout failed; restoring the previous API container." >&2
    if docker inspect unstructured-api >/dev/null 2>&1; then
      current_image=$(docker inspect --format '{{.Config.Image}}' unstructured-api)
      if [ "$current_image" != "$IMAGE" ]; then
        echo "Unexpected container found; refusing automatic rollback." >&2
        exit "$result"
      fi
      docker stop unstructured-api >/dev/null || true
      docker rename unstructured-api unstructured-api-terra-model-failed
    fi
    docker rename unstructured-api-before-terra-model unstructured-api
    docker start unstructured-api >/dev/null
  fi
  exit "$result"
}
trap rollback EXIT

if docker inspect unstructured-api >/dev/null 2>&1; then
  current_image=$(docker inspect --format '{{.Config.Image}}' unstructured-api)
  if [ "$current_image" = "$IMAGE" ]; then
    docker start unstructured-api >/dev/null
  else
    if [ "$current_image" != "$PREVIOUS_IMAGE" ] \
      || docker inspect unstructured-api-before-terra-model >/dev/null 2>&1 \
      || docker inspect unstructured-api-terra-model-failed >/dev/null 2>&1; then
      echo "Unexpected existing container; refusing to replace it." >&2
      exit 1
    fi
    docker rename unstructured-api unstructured-api-before-terra-model
    rollout_started=1
    docker stop --time 120 unstructured-api-before-terra-model >/dev/null
    start_api >/dev/null
    ready=0
    for attempt in $(seq 1 30); do
      status=$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 \
        -X POST http://127.0.0.1:8000/general/v0/general || true)
      if [ "$status" = '401' ]; then
        ready=1
        break
      fi
      sleep 2
    done
    if [ "$ready" -ne 1 ]; then
      echo "Updated API did not pass its unauthenticated request check." >&2
      exit 1
    fi
    rollout_started=0
  fi
else
  start_api >/dev/null
fi
trap - EXIT
