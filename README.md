# paisa

Self-hosted AI expense tracker. FastAPI + Postgres backend, React/Vite frontend, Docker Compose.

```
cp .env.example .env      # set JWT_SECRET
docker compose up --build # postgres, backend, ai-worker, frontend (http://localhost:3000)
```

The `backend` container runs `alembic upgrade head` before starting and exits if it fails; `ai-worker` never migrates.

## Local models (profile `llm`)

An optional compose profile runs two llama.cpp `llama-server` containers, `llm` (text) and `ocr` (receipt images), so SMS/email parsing and receipt OCR work with real models on a CPU-only machine:

```
docker compose --profile llm up -d
```

Then set, in `.env` (see the "Local models" block in `.env.example`): `LLM_BACKEND=openai_compat`, `OPENAI_COMPAT_BASE_URL=http://llm:8080/v1`, `OPENAI_COMPAT_MODEL=qwen3.5-2b`, `OCR_BACKEND=vlm`, `OCR_VLM_BASE_URL=http://ocr:8080/v1`.

- The models (`unsloth/Qwen3.5-2B-GGUF:Q4_K_M` and `ggml-org/GLM-OCR-GGUF:Q8_0`) are downloaded on first start, about 2.5 GB, into the `llama_cache` volume. Export `HUGGING_FACE_TOKEN` in your shell if the download needs one; it is never written to a file.
- **Size rule: every model must be at most about 3B parameters.** The target is cheap hardware with CPU inference. Do not point `LLM_HF_MODEL` or `OCR_HF_MODEL` at anything larger.
- A plain `docker compose up` still starts exactly four services; the model servers have no host ports.
