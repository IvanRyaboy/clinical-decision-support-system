from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    postgres_url: str
    qdrant_url: str
    extraction_url: str
    rules_url: str
    retrieval_url: str
    terminology_url: str
    ehr_url: str
    audit_url: str
    policy_url: str
    identity_url: str
    deepseek_api_key: str = ""
    llm_provider: Literal["deepseek"] = "deepseek"
    llm_model: str = "deepseek-flash"
    llm_base_url: str = "https://api.deepseek.com"
    extraction_mode: Literal["stub", "llm"] = "stub"
    generate_mode: Literal["llm", "template"] = "llm"
    llm_timeout_seconds: int = 30
    jwt_secret: str = "dev-secret"
    auth_required: bool = True
    # Открытая регистрация в identity. false — пользователей создаёт только CLI create_user.py.
    allow_registration: bool = False
    log_level: str = "INFO"
    ruleset_path: str = "/app/data/rules/rules_v1.json"
    fever_threshold_celsius: float = 38.0
    patients_path: str = "/app/data/patients.json"
    ehr_timeout_seconds: float = 2.0
    # Threshold для fallback расширения на adult при age=None. RRF range [0.1667..1.0];
    # 0.5 — эмпирический разделитель между релевантным и мусором.
    retrieval_unknown_age_score_threshold: float = 0.5
    # Маскирование PII в gateway перед extraction (облачная LLM). false — только на синтетике.
    pii_masking_enabled: bool = True

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()  # type: ignore[call-arg]
