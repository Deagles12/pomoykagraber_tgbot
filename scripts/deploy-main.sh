#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
state_dir=$(git rev-parse --absolute-git-dir)
state_file="$state_dir/bot-deployed-sha"

exec 9>"$state_dir/bot-deploy.lock"
flock -n 9 || exit 0

if [[ $(git symbolic-ref --quiet --short HEAD) != main ]]; then
    echo "Auto-deploy requires a checkout on main." >&2
    exit 1
fi

if [[ -n $(git status --porcelain --untracked-files=no) ]]; then
    echo "Auto-deploy requires a clean working tree for tracked files." >&2
    exit 1
fi

if [[ ! -r .env ]]; then
    echo "Create and configure .env before enabling auto-deploy." >&2
    exit 1
fi

export GIT_TERMINAL_PROMPT=0
export GIT_SSH_COMMAND="${GIT_SSH_COMMAND:-ssh -o BatchMode=yes}"
git fetch --quiet origin refs/heads/main
target=$(git rev-parse --verify FETCH_HEAD)

if ! git merge-base --is-ancestor HEAD "$target"; then
    echo "Local main has commits outside origin/main. Resolve before deploying." >&2
    exit 1
fi

deployed=""
if [[ -f $state_file ]]; then
    read -r deployed < "$state_file"
fi
if [[ $(git rev-parse HEAD) == "$target" && $deployed == "$target" ]]; then
    exit 0
fi

git merge --ff-only "$target"
docker compose build
docker compose up -d --no-build --wait --wait-timeout 60

printf '%s\n' "$target" > "$state_file.tmp"
mv -- "$state_file.tmp" "$state_file"
printf 'Deployed %s\n' "$target"
