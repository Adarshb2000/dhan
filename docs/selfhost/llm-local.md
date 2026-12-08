# Local LLM

Setup starts two extra containers (profile `llm`) running llama.cpp: a text model for SMS/email parsing and a vision model for receipt OCR. Models are at most about 3B parameters and run on the CPU.

- Needs about 4 GB of free RAM and about 2.5 GB of disk. The first start downloads the models into the `llama_cache` Docker volume, which can take several minutes; `docker compose up --wait` waits for it.
- Parsing takes seconds, a receipt about a minute on a small CPU.
- If a download is rate-limited, run setup with `HUGGING_FACE_TOKEN` exported in your shell (a free Hugging Face token). It is never written to a file.
- To switch to a remote model later, run `./setup.sh` and answer "no" to the local LLM question.

## Unloading when idle

Both model servers unload their model after a period without requests, which frees its RAM (or GPU memory). The next request loads it again.

- `LLM_IDLE_SECONDS` in `.env` sets the period. The default is 300 (5 minutes). `0` means never unload. After changing it, run `docker compose up -d`.
- The first request after an idle period is slower: on a CPU it waits a few seconds while the model reloads, a little longer on a slow disk. Nothing fails; paisa waits for the model. `LLM_TIMEOUT` (default 180 seconds) and `OCR_VLM_TIMEOUT` (default 300) set how long it waits, and both should stay above 180 for local models.
- Docker's health checks do not wake the model, and a sleeping server still reports healthy, so `docker compose ps` looks the same either way.
- To use an NVIDIA GPU instead of the CPU, see [llm-gpu.md](llm-gpu.md).
