from __future__ import annotations

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .data import DataError
from .observations import Observations
from .predictor import Predictor


class DriverView(BaseModel):
    orders: list[dict] = Field(default_factory=list, max_length=20000)
    feed_snapshots: list[dict] = Field(default_factory=list, max_length=10000)
    smart_notifications: list[dict] = Field(default_factory=list, max_length=10000)


class ForecastRequest(BaseModel):
    text: str = Field(
        default="Где ожидается спрос на ближайшие 60 минут?",
        min_length=1,
        max_length=1000,
    )
    as_of: str | None = None
    driver_id: str | None = None
    observations: DriverView = Field(default_factory=DriverView)
    top_k: int = Field(default=3, ge=1, le=20)
    method: str = "neural"


def create_app(model_path: str) -> FastAPI:
    predictor = Predictor(model_path)
    app = FastAPI(
        title="Driver Demand",
        version="0.1.0",
        description="Прогноз общего спроса по зонам на основе наблюдений одного водителя",
    )

    @app.get("/health")
    def health():
        return {
            "status": "ok",
            "zones": len(predictor.zones),
            "timezone": str(predictor.timezone),
            "context_trained": predictor.artifact["context_trained"],
        }

    @app.post("/forecast")
    def forecast(request: ForecastRequest):
        try:
            view = request.observations.model_dump()
            if request.driver_id is not None:
                # Request explicitly represents one driver's view; reject accidental mixes.
                drivers = {
                    str(row.get("driver_id", ""))
                    for key in ("feed_snapshots", "smart_notifications")
                    for row in view[key]
                }
                if drivers - {request.driver_id}:
                    raise DataError("В запросе есть наблюдения другого водителя")
            return predictor.forecast(
                text=request.text,
                as_of=request.as_of,
                driver_id=request.driver_id,
                observations=Observations.from_records(view),
                top_k=request.top_k,
                method=request.method,
            )
        except (DataError, ValueError, TypeError, OverflowError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    return app
