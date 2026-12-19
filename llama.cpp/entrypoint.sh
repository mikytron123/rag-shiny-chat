#!/usr/bin/env bash
set -euo pipefail

: "${LLM:?Set LLM to a Hugging Face GGUF repo, optionally with a filename}"

exec /app/llama-server \
  --hf-repo "$LLM" \
  --host 0.0.0.0 \
  --port "${LLAMA_CPP_PORT:-8080}" \
  --metrics
