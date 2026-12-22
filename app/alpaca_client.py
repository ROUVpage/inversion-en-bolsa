from __future__ import annotations

import os
from typing import Any

from dotenv import load_dotenv

load_dotenv()


class AlpacaGateway:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.api_key = os.getenv("ALPACA_API_KEY", "").strip()
        self.secret_key = os.getenv("ALPACA_SECRET_KEY", "").strip()
        self.is_paper = os.getenv("ALPACA_PAPER", "true").strip().lower() == "true"
        self._client: Any | None = None

    def status(self) -> dict[str, Any]:
        configured = bool(self.api_key and self.secret_key)
        return {
            "provider": "Alpaca",
            "configured": configured,
            "paper": self.is_paper,
            "connected": False,
            "message": "Credenciales Paper detectadas" if configured and self.is_paper else (
                "Faltan credenciales en .env" if not configured else "Modo live detectado; las órdenes están bloqueadas"
            ),
        }

    def _trading_client(self) -> Any:
        if not self.is_paper:
            raise RuntimeError("Este dashboard solo permite ejecución Paper. Define ALPACA_PAPER=true.")
        if not self.api_key or not self.secret_key:
            raise RuntimeError("Configura ALPACA_API_KEY y ALPACA_SECRET_KEY en .env para usar Paper Trading.")
        if self._client is None:
            try:
                from alpaca.trading.client import TradingClient
            except ImportError as error:
                raise RuntimeError("alpaca-py no está instalado en este entorno.") from error
            self._client = TradingClient(self.api_key, self.secret_key, paper=True)
        return self._client

    def submit_limit_buy(self, ticker: str, quantity: int, limit_price: float) -> dict[str, Any]:
        if not self.config["safety"]["paper_trading_default"]:
            raise RuntimeError("El modo de trading Paper está desactivado en la configuración.")
        client = self._trading_client()
        try:
            from alpaca.trading.enums import OrderSide, TimeInForce
            from alpaca.trading.requests import LimitOrderRequest
        except ImportError as error:
            raise RuntimeError("alpaca-py no está instalado en este entorno.") from error
        order = client.submit_order(
            order_data=LimitOrderRequest(
                symbol=ticker,
                qty=quantity,
                side=OrderSide.BUY,
                time_in_force=TimeInForce.DAY,
                limit_price=limit_price,
            )
        )
        return {
            "id": str(order.id),
            "status": str(order.status),
            "symbol": order.symbol,
            "qty": str(order.qty),
            "limit_price": str(order.limit_price),
        }

    def close_all_positions(self) -> dict[str, Any]:
        if not self.config["safety"]["paper_trading_default"]:
            raise RuntimeError("El cierre automático solo está habilitado para Paper Trading.")
        client = self._trading_client()
        responses = client.close_all_positions(cancel_orders=True)
        return {
            "submitted": True,
            "paper": True,
            "closed_positions": [
                {"symbol": response.symbol, "status": str(response.status)}
                for response in responses
            ],
        }
