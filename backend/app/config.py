from typing import List, Literal
from urllib.parse import urlsplit

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Database
    database_url: str = Field(default="postgresql+asyncpg://paisa:paisa@postgres:5432/paisa", alias="DATABASE_URL")
    postgres_db: str = Field(default="paisa", alias="POSTGRES_DB")
    postgres_user: str = Field(default="paisa", alias="POSTGRES_USER")
    postgres_password: str = Field(default="paisa", alias="POSTGRES_PASSWORD")

    # JWT
    jwt_secret: str = Field(alias="JWT_SECRET")
    jwt_algorithm: str = Field(default="HS256", alias="JWT_ALGORITHM")
    jwt_expire_days: int = Field(default=7, alias="JWT_EXPIRE_DAYS")

    # CORS — comma-separated list; split into a list on access.
    cors_origins_raw: str = Field(default="http://localhost:3426", alias="CORS_ORIGINS")

    # Public sign-up (POST /auth/register). Off by default: the admin creates users.
    allow_signup: bool = Field(default=False, alias="ALLOW_SIGNUP")
    # First-start admin password (app.auth.bootstrap). Empty: a random one is generated and logged.
    admin_password: str = Field(default="", alias="ADMIN_PASSWORD")

    # How the client IP reaches the app: none | caddy | host | docker | custom (see docs/selfhost).
    # With "none" or "caddy" the paisa-network gateway address is not a real client
    # (docker-proxy and Docker Desktop hide it), so the login rate limit is skipped for it (see app.auth.ratelimit.should_limit).
    proxy_mode: str = Field(default="none", alias="PROXY_MODE")
    docker_gateway_ip: str = Field(default="172.28.0.1", alias="DOCKER_GATEWAY_IP")

    # AI/LLM
    llm_backend: str = Field(default="llamacpp", alias="LLM_BACKEND")
    model_path: str = Field(default="/data/models/qwen2.5-3b-instruct-q4_k_m.gguf", alias="MODEL_PATH")
    n_gpu_layers: int = Field(default=0, alias="N_GPU_LAYERS")
    ai_worker_poll_interval: float = Field(default=15, alias="AI_WORKER_POLL_INTERVAL")
    openai_compat_base_url: str = Field(default="https://openrouter.ai/api/v1", alias="OPENAI_COMPAT_BASE_URL")
    openai_compat_api_key: str = Field(default="", alias="OPENAI_COMPAT_API_KEY")
    openai_compat_model: str = Field(default="", alias="OPENAI_COMPAT_MODEL")
    # Seconds one LLM request may take, and how long a sleeping local server (LLM_IDLE_SECONDS) is
    # waited for while its model loads. Keep it at 180 or more for local models.
    llm_timeout: float = Field(default=180, alias="LLM_TIMEOUT")
    # True (default; compose runs one worker): startup/idle recovery requeues ALL
    # 'processing' tasks. False: only tasks claimed by this worker id.
    ai_worker_single_instance: bool = Field(default=True, alias="AI_WORKER_SINGLE_INSTANCE")
    # Total decoded size of one email request's attachments (default 10 MiB).
    max_attachment_bytes: int = Field(default=10 * 1024 * 1024, alias="MAX_ATTACHMENT_BYTES")

    # OCR for receipts: paddle (default, real PaddleOCR) | vlm (llama-server) | mock (tests / local dev)
    ocr_backend: str = Field(default="paddle", alias="OCR_BACKEND")
    # OCR_BACKEND=vlm: a vision-language model behind an OpenAI-style endpoint (llama-server).
    ocr_vlm_base_url: str = Field(default="http://llm:8080/v1", alias="OCR_VLM_BASE_URL")
    ocr_vlm_model: str = Field(default="ocr", alias="OCR_VLM_MODEL")
    ocr_vlm_prompt: str = Field(default="Text Recognition:", alias="OCR_VLM_PROMPT")
    ocr_vlm_timeout: float = Field(default=300, alias="OCR_VLM_TIMEOUT")

    # Currency (Frankfurter — unauthenticated, no key)
    currency_api_url: str = Field(default="https://api.frankfurter.dev/v1", alias="CURRENCY_API_URL")

    # Investments: free end-of-day price sources (public, no key)
    amfi_nav_url: str = Field(default="https://portal.amfiindia.com/spages/NAVAll.txt", alias="AMFI_NAV_URL")
    nse_bhavcopy_url_template: str = Field(
        default="https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{YYYYMMDD}_F_0000.csv.zip",
        alias="NSE_BHAVCOPY_URL_TEMPLATE",
    )

    # Remembered document passwords: comma-separated Fernet keys (first encrypts, all decrypt).
    # Empty or invalid: remembering is disabled; asking each time still works.
    secrets_key: str = Field(default="", alias="SECRETS_KEY")

    # Investment emails: a sender whose domain ends with one of these (at a dot boundary) is a broker/depository.
    investment_sender_domains_raw: str = Field(
        default="zerodha.com,zerodha.net,groww.in,cdslindia.com,cdslstatement.com,nsdl.co.in,nsdl.com,"
        "camsonline.com,kfintech.com,upstox.com,angelone.in",
        alias="INVESTMENT_SENDER_DOMAINS",
    )

    # Mail receiver (Phase 12). Empty MAIL_DOMAIN disables mail ingestion. Mail also needs SECRETS_KEY.
    mail_domain: str = Field(default="", alias="MAIL_DOMAIN")
    # Largest accepted raw message (default 25 MiB).
    mail_max_bytes: int = Field(default=26214400, alias="MAIL_MAX_BYTES")
    # Old-mail import (Settings > Sync data): total upload bytes per import (default 4 GiB) and messages per import.
    mail_import_max_bytes: int = Field(default=4 * 1024**3, alias="MAIL_IMPORT_MAX_BYTES")
    mail_import_max_messages: int = Field(default=100_000, alias="MAIL_IMPORT_MAX_MESSAGES")
    # Public host name of the MX target; names the self-signed certificate and the SMTP greeting
    # (falls back to MAIL_DOMAIN).
    mail_mx_host: str = Field(default="", alias="MAIL_MX_HOST")
    # Optional STARTTLS certificate and key paths for the SMTP receiver; empty: a self-signed one is generated.
    mail_tls_cert: str = Field(default="", alias="MAIL_TLS_CERT")
    mail_tls_key: str = Field(default="", alias="MAIL_TLS_KEY")
    # Shared secret for POST /mail/inbound (Cloudflare Email Worker). Empty: the endpoint does not exist.
    mail_inbound_token: str = Field(default="", alias="MAIL_INBOUND_TOKEN")

    # Public address and server email (Phase 24). PUBLIC_URL is what users open, no trailing slash: links in email
    # and passkeys need it. Empty SMTP_HOST means email is off and everything behaves as before.
    public_url: str = Field(default="", alias="PUBLIC_URL")
    smtp_host: str = Field(default="", alias="SMTP_HOST")
    smtp_port: int = Field(default=587, alias="SMTP_PORT")
    smtp_user: str = Field(default="", alias="SMTP_USER")
    smtp_password: str = Field(default="", alias="SMTP_PASSWORD")
    smtp_from: str = Field(default="", alias="SMTP_FROM")
    # none | starttls | tls
    smtp_security: Literal["none", "starttls", "tls"] = Field(default="starttls", alias="SMTP_SECURITY")
    # false: accept a self-signed certificate (a relay on the same machine).
    smtp_verify_cert: bool = Field(default=True, alias="SMTP_VERIFY_CERT")
    # Passkeys belong to this domain: the host of PUBLIC_URL or a parent of it. Empty: the host of PUBLIC_URL.
    webauthn_rp_id: str = Field(default="", alias="WEBAUTHN_RP_ID")

    # Data
    data_dir: str = Field(default="/data", alias="DATA_DIR")

    @property
    def cors_origins(self) -> List[str]:
        return [origin.strip() for origin in self.cors_origins_raw.split(",") if origin.strip()]

    @property
    def email_enabled(self) -> bool:
        return bool(self.smtp_host.strip() and self.smtp_from.strip() and self.public_url.strip())

    @property
    def passkey_origin(self) -> str:
        """scheme://host[:port] of PUBLIC_URL: the only origin a passkey ceremony is accepted from."""
        parts = urlsplit(self.public_url.strip())
        scheme = parts.scheme.lower()
        try:
            host, port = (parts.hostname or "").lower(), parts.port
        except ValueError:
            return ""
        if not scheme or not host:
            return ""
        if ":" in host:  # IPv6 literal
            host = f"[{host}]"
        default = {"https": 443, "http": 80}.get(scheme)
        return f"{scheme}://{host}" + (f":{port}" if port and port != default else "")

    @property
    def passkey_rp_id(self) -> str:
        """The domain passkeys belong to: WEBAUTHN_RP_ID, else the host of PUBLIC_URL. Lowercase."""
        host = (urlsplit(self.public_url.strip()).hostname or "").lower()
        return (self.webauthn_rp_id.strip().lower().rstrip(".") or host)

    @property
    def passkeys_enabled(self) -> bool:
        url = self.public_url.strip()
        if not (url.startswith("https://") or url.startswith("http://localhost")):
            return False
        # The RP ID must be the host or a parent domain of it, or no browser would accept the ceremony.
        host = (urlsplit(url).hostname or "").lower()
        rp = self.passkey_rp_id
        return bool(rp) and (host == rp or host.endswith("." + rp))

    @property
    def investment_sender_domains(self) -> List[str]:
        return [d.strip().lower().lstrip(".") for d in self.investment_sender_domains_raw.split(",") if d.strip()]

    # protected_namespaces: "model_path" is a setting, not a pydantic model_ attribute (silences a startup warning).
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", case_sensitive=False, protected_namespaces=("settings_",)
    )


settings = Settings()
