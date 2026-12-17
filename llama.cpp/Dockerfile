FROM ghcr.io/ggml-org/llama.cpp:server-cuda

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
ENTRYPOINT ["/usr/bin/bash", "/usr/local/bin/entrypoint.sh"]
