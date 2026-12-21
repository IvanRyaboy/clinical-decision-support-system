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
    llm_provider: str = "deepseek"
    llm_base_url: str = "https://llm.azati.ai/v1"
    deepseek_api_key: str = ""
    openai_api_key: str = ""
    llm_model: str = "Azati Fast"
    jwt_secret: str = "dev-secret"
    log_level: str = "INFO"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()  # type: ignore[call-arg]
