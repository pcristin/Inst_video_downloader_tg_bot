#!/bin/sh
# Exercise the operator commands using the CI image and a disposable volume.
set -eu
stack=$(mktemp -d)
export COMPOSE="docker compose -p session-smoke-$$ -f $stack/compose.yml"
trap '$COMPOSE down --volumes; rm -f "$stack/compose.yml"; rmdir "$stack"' EXIT
cat > "$stack/compose.yml" <<'YAML'
services:
  instagram-video-bot:
    image: inst-video-downloader-tg-bot:ci
    read_only: true
    volumes:
      - sessions:/app/sessions
volumes:
  sessions:
YAML
run_python() {
    $COMPOSE run --rm --no-deps --entrypoint /app/.venv/bin/python instagram-video-bot -c "$1"
}
make sessions-backup sessions-restore
run_python 'from pathlib import Path; Path("sessions/sample.json").write_text("{}")'
make sessions-backup sessions-clean
run_python 'from pathlib import Path; assert not Path("sessions/sample.json").exists()'
make sessions-restore
run_python 'from pathlib import Path; assert Path("sessions/sample.json").read_text() == "{}"'
run_python 'from pathlib import Path; Path("sessions/backup/sample.json").unlink(); Path("sessions/backup/sample.json").mkdir()'
if make sessions-backup; then
    echo "Backup unexpectedly succeeded with a directory at the destination" >&2
    exit 1
fi
