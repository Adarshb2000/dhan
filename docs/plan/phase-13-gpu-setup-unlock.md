# Phase 13: GPU and idle unload, first sign-in setup, unlock prompt for every locked PDF

Owner decisions (2026-12-08). The casino moves to Phase 14.

## 13.1 Local models: optional NVIDIA GPU, unload when idle

- **GPU is opt-in by asking, never detected.** `setup.sh` asks only when the LLM answer is "local": "Is an NVIDIA GPU already set up for Docker (driver plus NVIDIA Container Toolkit, so `docker run --rm --gpus all ubuntu nvidia-smi` works)? [y/N]". The default is no.
  - The answer is stored as `LLM_GPU=nvidia|none` in `.env`; non-interactive mode uses `PAISA_LLM_GPU`.
  - With `nvidia`, setup writes `COMPOSE_FILE=docker-compose.yml:docker-compose.gpu.yml`, so a plain `docker compose up -d` uses the GPU. Nobody passes `-f` by hand.
  - `docker-compose.gpu.yml` overrides `llm` and `ocr`:
    - the image is the CUDA build of llama.cpp (`server-cuda`), pinned by digest to the same build as the CPU image;
    - it reserves NVIDIA devices (`deploy.resources.reservations.devices`: driver nvidia, count all, capabilities gpu);
    - it offloads all layers to the GPU.
  - Only NVIDIA is supported. The guide `docs/selfhost/llm-gpu.md` covers:
    - the prerequisites, with a link to the NVIDIA Container Toolkit install;
    - the check command;
    - what to do if containers fail to start (set `LLM_GPU=none`, re-run setup);
    - that Docker Desktop on macOS has no GPU passthrough;
    - that AMD/Intel GPUs are not supported yet.
- **Unload when idle, CPU and GPU alike.** Both model servers use llama-server's `--sleep-idle-seconds`, which exists in the pinned image. The value comes from `LLM_IDLE_SECONDS` (default 300; 0 = never unload).
  - An idle model frees its RAM or VRAM, and the next request loads it again.
  - **Must hold:**
    - the Docker healthcheck does not count as activity and does not wake the server;
    - a sleeping server still reports healthy;
    - the backend and worker timeouts cover a cold load: a waking server must not produce `LLMError`.
  - The architect verifies these on the real stack before approval. If `/health` wakes the server, the healthcheck switches to something that does not.

## 13.2 First sign-in setup page

- After the forced credentials change (or the first login of a user who was never forced), the user sees **Set up** once.
  - Everything on it is optional, and **Skip** finishes it.
  - Completion is stored server-side: `users.setup_completed_at`, nullable. A NULL value means show the page.
  - The existing localStorage tour stays and follows after it.
- **Fields:**
  - full name and date of birth, stored as they are today: plain columns. These feed the password guesser.
  - PAN, stored encrypted as a `pan` secret.
  - **document passwords**: any number of (label, password) rows, stored encrypted as `pdf_password` secrets.
  - Short explanatory text: these are tried automatically on locked bank statements and receipts, are stored encrypted on this server, and can be changed in Settings.
- Uses the existing secrets service and `SECRETS_KEY`, plus the existing profile update. No new crypto.
- The admin bootstrap user gets the same page after their forced change. Admin-created users get it after theirs.
- Settings keeps editing all of it.

## 13.3 Unlock prompt for every locked PDF

- **No locked PDF is dropped.** Whatever the source:
  - receipt upload;
  - share target;
  - mail attachment (statement or not);
  - any other PDF path.
- **What happens to a locked PDF:**
  1. Automatic guesses run first: profile patterns, then stored secrets, as today.
  2. If they all fail, the file is kept as it arrived (a locked PDF is already encrypted by its own password; no stored file is encrypted at rest today, and this phase does not add that).
  3. The document waits as **needs password**.
- **The review page.** The existing review page that asks for statement passwords becomes the single place for every locked document. It lists:
  - what the document is (receipt, statement, attachment);
  - where it came from;
  - when it arrived.
- **Unlocking:**
  - A password field, with "Remember this password" checked by default.
  - The existing wrong-attempt limit applies.
  - On success, the document goes through its normal pipeline: a receipt becomes a transaction, a statement becomes holdings.
  - With remember checked, the password is saved encrypted. It becomes a stored candidate for every later PDF, tried before the user is asked.
- **Saving a new password retries waiting documents.** This covers both ways of saving: during an unlock, or in Settings / the setup page.
  - Every other document still waiting for a password is retried in the background with that password.
  - Those that open go through their pipeline without asking.
- Discarding a locked document deletes its file.
- Mail sealing is unchanged: the Inbox still shows the sealed mail. Its chip links to the review page while the attachment waits.

## Notes

- New migration `0002_...` on top of `0001_initial` (from now on, migrations are normal additive revisions).
- Out of scope: AMD/Intel GPUs, on-demand container start/stop, encrypting name and date of birth.
