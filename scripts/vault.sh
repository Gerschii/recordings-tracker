#!/usr/bin/env bash
# Keep the loan data scrambled in the public repo.
#   unlock: data.enc -> data/   (needs DATA_KEY)
#   lock:   data/    -> data.enc
# data/aliases.json (public company-name fixes) stays readable; page images are never stored.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${DATA_KEY:?DATA_KEY secret is not set}"
case "${1:-}" in
  unlock)
    [ -f data.enc ] || { echo "no data.enc yet"; exit 0; }
    openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass env:DATA_KEY -in data.enc | tar -xzf -
    echo "unlocked data/";;
  lock)
    tar --exclude='data/images' --exclude='data/aliases.json' -czf - data \
      | openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -pass env:DATA_KEY -out data.enc
    echo "locked data/ -> data.enc ($(du -h data.enc | cut -f1))";;
  *) echo "usage: vault.sh unlock|lock"; exit 2;;
esac
