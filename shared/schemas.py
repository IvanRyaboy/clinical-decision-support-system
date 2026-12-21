from typing import Literal

from pydantic import BaseModel


class HealthStatus(BaseModel):
    service: str
    status: Literal["ok", "degraded", "down"]
    checks: dict[str, bool] = {}
    version: str = "0.1.0"
