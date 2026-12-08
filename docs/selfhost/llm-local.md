# Local LLM

Setup starts two extra containers (profile `llm`) running llama.cpp: a text model for SMS/email parsing and a vision model for receipt OCR. Models are at most about 3B parameters and run on the CPU.

- Needs about 4 GB of free RAM and about 2.5 GB of disk. The first start downloads the models into the `llama_cache` Docker volume, which can take several minutes; `docker compose up --wait` waits for it.
- Parsing takes seconds, a receipt about a minute on a small CPU.
- If a download is rate-limited, run setup with `HUGGING_FACE_TOKEN` exported in your shell (a free Hugging Face token). It is never written to a file.
- To switch to a remote model later, run `./setup.sh` and answer "no" to the local LLM question.
