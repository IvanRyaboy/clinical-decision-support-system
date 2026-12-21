from fastapi import FastAPI

from shared.logging import RequestLoggingMiddleware, configure_logging
from shared.schemas import HealthStatus, RetrievalRequest, RetrievalResult

SERVICE = "retrieval"

configure_logging(SERVICE)
app = FastAPI(title="cdss-retrieval")
app.add_middleware(RequestLoggingMiddleware, service=SERVICE)


@app.get("/health", response_model=HealthStatus)
async def health() -> HealthStatus:
    # Qdrant намеренно не проверяется: без загруженных данных сервис не должен падать.
    return HealthStatus(service=SERVICE, status="ok", checks={})


@app.post("/search", response_model=RetrievalResult)
async def search(body: RetrievalRequest) -> RetrievalResult:
    # Заглушка: подключение к Qdrant — на следующих фазах.
    return RetrievalResult(chunks=[])
