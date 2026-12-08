# Remote LLM

Setup asks for three things: the base URL of an OpenAI-compatible API (it must serve `/chat/completions`), an API key, and a model name.

Examples:

- OpenRouter: `https://openrouter.ai/api/v1`, a key from your OpenRouter account, a model such as `qwen/qwen-2.5-7b-instruct`.
- OpenAI: `https://api.openai.com/v1`.
- A server of your own (llama.cpp, vLLM): its `/v1` URL; leave the key empty if it needs none. Reach it from the containers by an address they can resolve (not `localhost`; use the host's LAN IP or `host.docker.internal`).

Receipt OCR stays on the built-in PaddleOCR. SMS and email text is sent to the service you choose, so pick one you trust with that data, or use the [local LLM](llm-local.md).
