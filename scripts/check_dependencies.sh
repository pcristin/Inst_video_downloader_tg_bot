#!/bin/bash
# Check a committed snapshot only. Never mount the live checkout or bot data.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
ref=$(git rev-parse HEAD)
image=inst-video-bot:compat
case ${1:-latest} in
    locked|latest) mode=${1:-latest} ;;
    *) echo "Usage: $0 [locked|latest]" >&2; exit 2 ;;
esac

echo "Checking $mode dependencies for $ref"
git archive "$ref" Dockerfile .python-version pyproject.toml uv.lock |
    docker build --target builder -t "$image-base" -
docker build -t "$image-tools" - <<'BUILD'
FROM inst-video-bot:compat-base
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg gcc libc6-dev make && rm -rf /var/lib/apt/lists/*
RUN uv sync --locked --no-install-project --group dev
BUILD

candidate="$image-tools"
if [[ $mode == latest ]]; then
    # Only take wheels. Run the actual tests with networking disabled.
    candidate="$image-latest"
    docker build --build-arg "CHECK_DATE=$(date -u +%F)" -t "$candidate" - <<'BUILD'
FROM inst-video-bot:compat-tools
ARG CHECK_DATE
RUN echo "Checking available releases on $CHECK_DATE" && uv pip list --outdated
RUN python -c 'import tomllib; deps=tomllib.load(open("pyproject.toml","rb"))["project"]["dependencies"]; print("\n".join(dep.replace("==", ">=", 1) for dep in deps))' > /tmp/runtime.txt \
    && uv pip install --upgrade --only-binary :all: -r /tmp/runtime.txt \
    && uv pip check
BUILD
fi

git archive "$ref" | docker run --rm -i --network none --read-only \
    --cap-drop ALL --security-opt no-new-privileges --pids-limit 256 \
    --cpus 1.5 --memory 1g --tmpfs /tmp:rw,exec,nosuid,size=384m \
    "$candidate" sh -ec '
        mkdir /tmp/checkout
        cd /tmp/checkout
        tar --no-same-owner -xf -
        /app/.venv/bin/python -B -m pytest -q tests --tb=short -rs
    '
