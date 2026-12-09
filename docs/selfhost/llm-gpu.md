# Local LLM on an NVIDIA GPU

The local models (see [llm-local.md](llm-local.md)) run on the CPU by default. With an NVIDIA GPU they run much faster, and the idle unload frees the GPU memory too. Only NVIDIA is supported.

## Prerequisites

- A Linux host with an NVIDIA GPU and the NVIDIA driver installed.
- The NVIDIA Container Toolkit, so Docker can pass the GPU to containers. Follow the official guide: <https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html>, including the step that configures Docker and restarts it.
- Enough GPU memory for the models: a few GB is enough, as both models have at most about 3B parameters.

## Check it first

Run this on the host:

```
docker run --rm --gpus all ubuntu nvidia-smi
```

If it prints a table with your GPU, Docker can use it. If it fails, fix that first (see Troubleshooting); paisa will not start its model containers until it works.

## Turn it on

Run `./setup.sh`, answer yes to the local language model, then yes to the NVIDIA GPU question. Setup never detects the GPU; it relies on your answer. For automation use `PAISA_LLM=local PAISA_LLM_GPU=nvidia`.

Setup writes two lines to `.env`:

```
LLM_GPU=nvidia
COMPOSE_FILE=docker-compose.yml:docker-compose.gpu.yml
```

`COMPOSE_FILE` makes every plain `docker compose up -d` also read `docker-compose.gpu.yml`, so you never pass `-f` by hand. That file switches the `llm` service to the CUDA build of llama.cpp (the same version as the CPU image) and reserves the NVIDIA devices for it. llama.cpp then places only the layers that fit in free GPU memory on the GPU and runs the rest on the CPU (`--fit`), so a small card (for example 4 GB) still works, just slower. Only one model (text or OCR) is loaded at a time.

To confirm, run `docker compose logs llm` and look for lines about CUDA devices and layers offloaded to the GPU, or run `nvidia-smi` on the host while a request is processed.

## Switch back to the CPU

Either run `./setup.sh` again and answer no to the GPU question, or edit `.env` by hand: set `LLM_GPU=none` and delete the `COMPOSE_FILE` line. Never leave it as an empty `COMPOSE_FILE=`: that makes every `docker compose` command fail. Then run `docker compose up -d`.

Answering "no" to the local language model question (using a remote model) also removes the GPU settings.

## Troubleshooting

**`could not select device driver "nvidia" with capabilities: [[gpu]]`** (or the `llm` container will not start). Docker cannot see the NVIDIA runtime. Install the NVIDIA Container Toolkit, run `sudo nvidia-ctk runtime configure --runtime=docker`, restart Docker, and repeat the check command above. If you cannot fix it now, switch back to the CPU as described above; the rest of paisa keeps working either way.

**The check command works but the containers fail or are slow.** Read `docker compose logs llm`. If another program is using most of the GPU memory, llama.cpp puts more of the model on the CPU and it is slow; free the memory or switch back to the CPU.

## Not supported

- Docker Desktop on macOS has no GPU passthrough, so there is no GPU option there. Use the CPU models or a remote model.
- AMD and Intel GPUs are not supported yet.
- The CUDA image is built for linux/amd64 only, so GPU hosts on arm64 cannot use it.
