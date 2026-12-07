from typing import List

from pydantic import Field
from pydantic_settings import BaseSettings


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
    cors_origins_raw: str = Field(default="http://localhost:3000", alias="CORS_ORIGINS")

    # AI/LLM
    llm_backend: str = Field(default="llamacpp", alias="LLM_BACKEND")
    model_path: str = Field(default="/data/models/qwen2.5-3b-instruct-q4_k_m.gguf", alias="MODEL_PATH")
    n_gpu_layers: int = Field(default=0, alias="N_GPU_LAYERS")
    ai_worker_poll_interval: float = Field(default=15, alias="AI_WORKER_POLL_INTERVAL")

    # Currency (Frankfurter — unauthenticated, no key)
    currency_api_url: str = Field(default="https://api.frankfurter.app", alias="CURRENCY_API_URL")

    # Data
    data_dir: str = Field(default="/data", alias="DATA_DIR")

    @property
    def cors_origins(self) -> List[str]:
        return [origin.strip() for origin in self.cors_origins_raw.split(",") if origin.strip()]

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        case_sensitive = False


settings = Settings()
