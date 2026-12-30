"""HTTP endpoints of the simulated crypto experiment."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.crypto.backtest import backtest_status, start_backtest
from app.crypto.feed import CoinbaseFeed
from app.crypto.live import pause_experiment, snapshot, start_experiment


class BacktestRequest(BaseModel):
    days: int = Field(default=180, ge=30, le=365)


def create_router(get_path: Callable[[], Path], feed_factory: Callable[[], CoinbaseFeed] = CoinbaseFeed) -> APIRouter:
    router = APIRouter(prefix="/api/crypto", tags=["crypto simulation"])

    @router.get("")
    def status() -> dict:
        return snapshot(get_path())

    @router.post("/start")
    def start() -> dict:
        start_experiment(get_path())
        return snapshot(get_path())

    @router.post("/pause")
    def pause() -> dict:
        pause_experiment(get_path())
        return snapshot(get_path())

    @router.get("/backtest")
    def backtest() -> dict:
        return backtest_status(get_path())

    @router.post("/backtest", status_code=202)
    def run_backtest(body: BacktestRequest | None = None) -> dict:
        if not start_backtest(get_path(), (body or BacktestRequest()).days, feed_factory):
            raise HTTPException(status_code=409, detail="A backtest is already running.")
        return {"started": True}

    return router
