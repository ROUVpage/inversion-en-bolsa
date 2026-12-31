from __future__ import annotations

import os
import threading
import uuid
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from requests.adapters import HTTPAdapter

load_dotenv()


class _MarketTimeoutAdapter(HTTPAdapter):
    def send(self, request: Any, **kwargs: Any) -> Any:
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = (2, 2)
        return super().send(request, **kwargs)


class AlpacaGateway:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.api_key = os.getenv("ALPACA_API_KEY", "").strip()
        self.secret_key = os.getenv("ALPACA_SECRET_KEY", "").strip()
        self.is_paper = os.getenv("ALPACA_PAPER", "true").strip().lower() == "true"
        self.data_feed = os.getenv("ALPACA_DATA_FEED", "iex").strip().lower()
        self._client: Any | None = None
        self._data_client: Any | None = None
        self._data_client_lock = threading.Lock()

    def status(self) -> dict[str, Any]:
        configured = bool(self.api_key and self.secret_key)
        if not configured:
            return {
                "provider": "Alpaca",
                "configured": False,
                "paper": self.is_paper,
                "connected": False,
                "data_feed": self.data_feed,
                "message": "Faltan credenciales en .env",
            }
        if not self.is_paper:
            return {
                "provider": "Alpaca",
                "configured": True,
                "paper": False,
                "connected": False,
                "data_feed": self.data_feed,
                "message": "Modo live detectado; las órdenes están bloqueadas",
            }
        try:
            account = self._trading_client().get_account()
            return {
                "provider": "Alpaca",
                "configured": True,
                "paper": True,
                "connected": True,
                "data_feed": self.data_feed,
                "message": f"Conectado a Alpaca Paper ({account.status})",
            }
        except Exception as error:
            return {
                "provider": "Alpaca",
                "configured": True,
                "paper": True,
                "connected": False,
                "data_feed": self.data_feed,
                "message": f"Credenciales presentes, pero Alpaca no pudo autenticar: {error}",
            }

    def _trading_client(self) -> Any:
        if not self.is_paper or not self.config["safety"]["paper_trading_default"]:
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

    def _market_data_client(self) -> Any:
        if not self.api_key or not self.secret_key:
            raise RuntimeError("Configura ALPACA_API_KEY y ALPACA_SECRET_KEY para consultar mercado.")
        with self._data_client_lock:
            if self._data_client is None:
                try:
                    from alpaca.data.historical import StockHistoricalDataClient
                except ImportError as error:
                    raise RuntimeError("alpaca-py no está instalado en este entorno.") from error
                self._data_client = StockHistoricalDataClient(self.api_key, self.secret_key)
                # alpaca-py does not expose a timeout for its market-data session.
                self._data_client._session.mount("https://", _MarketTimeoutAdapter())
        return self._data_client

    def _data_feed_value(self) -> Any:
        from alpaca.data.enums import DataFeed

        return DataFeed.SIP if self.data_feed == "sip" else DataFeed.IEX

    def get_news(self, symbols: list[str], limit: int = 50) -> list[dict[str, Any]]:
        from alpaca.data.historical import NewsClient
        from alpaca.data.requests import NewsRequest

        news_client = NewsClient(self.api_key, self.secret_key)
        response = news_client.get_news(
            NewsRequest(symbols=",".join(symbols), limit=limit, include_content=True, exclude_contentless=True)
        )
        articles = response.data if hasattr(response, "data") else (response.get("news") if isinstance(response, dict) else [])
        if isinstance(articles, dict):
            articles = articles.values()
        return [
            {
                "id": str(getattr(article, "id", "")),
                "headline": getattr(article, "headline", "") or "",
                "summary": getattr(article, "summary", "") or "",
                "content": getattr(article, "content", "") or "",
                "source": getattr(article, "source", "") or "",
                "url": getattr(article, "url", "") or "",
                "created_at": str(getattr(article, "created_at", "")),
                "symbols": [str(symbol) for symbol in (getattr(article, "symbols", []) or [])],
            }
            for article in articles
        ]

    def latest_quote(self, ticker: str) -> dict[str, float]:
        from alpaca.data.requests import StockLatestQuoteRequest

        response = self._market_data_client().get_stock_latest_quote(
            StockLatestQuoteRequest(symbol_or_symbols=ticker, feed=self._data_feed_value())
        )
        quote = response[ticker]
        return {"bid": float(quote.bid_price), "ask": float(quote.ask_price)}

    def latest_quotes(self, tickers: list[str]) -> dict[str, dict[str, float]]:
        from alpaca.data.requests import StockLatestQuoteRequest

        response = self._market_data_client().get_stock_latest_quote(
            StockLatestQuoteRequest(symbol_or_symbols=tickers, feed=self._data_feed_value())
        )
        quotes = {}
        for ticker in tickers:
            quote = response.get(ticker)
            if quote:
                quotes[ticker] = {"bid": float(quote.bid_price), "ask": float(quote.ask_price)}
        return quotes

    def latest_trade_price(self, ticker: str) -> float:
        from alpaca.data.requests import StockLatestTradeRequest

        response = self._market_data_client().get_stock_latest_trade(
            StockLatestTradeRequest(symbol_or_symbols=ticker, feed=self._data_feed_value())
        )
        return float(response[ticker].price)

    def market_snapshot(self, ticker: str) -> Any:
        from alpaca.data.requests import StockSnapshotRequest

        response = self._market_data_client().get_stock_snapshot(
            StockSnapshotRequest(symbol_or_symbols=ticker, feed=self._data_feed_value())
        )
        return response[ticker]

    def regular_session_bars(self, ticker: str, now: datetime) -> list[Any]:
        return self._session_bars(ticker, now, 9, 30)

    def premarket_session_bars(self, ticker: str, now: datetime) -> list[Any]:
        return self._session_bars(ticker, now, 4, 0)

    def _session_bars(self, ticker: str, now: datetime, hour: int, minute: int) -> list[Any]:
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        now = now.astimezone(ZoneInfo("America/New_York"))
        start = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now <= start:
            return []
        response = self._market_data_client().get_stock_bars(
            StockBarsRequest(
                symbol_or_symbols=ticker, start=start, end=now,
                timeframe=TimeFrame.Minute, feed=self._data_feed_value(),
            )
        )
        return response.data.get(ticker, [])

    def opening_range_bars(self, ticker: str, trading_day: date) -> list[dict[str, float]]:
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        market_tz = ZoneInfo("America/New_York")
        start = datetime.combine(trading_day, datetime.min.time(), market_tz).replace(hour=9, minute=30)
        end = datetime.combine(trading_day, datetime.min.time(), market_tz).replace(hour=9, minute=45)
        response = self._market_data_client().get_stock_bars(
            StockBarsRequest(
                symbol_or_symbols=ticker,
                start=start,
                end=end,
                timeframe=TimeFrame.Minute,
                feed=self._data_feed_value(),
            )
        )
        bars = response.data.get(ticker, [])
        return [
            {"high": float(bar.high), "vwap": float(bar.vw), "volume": float(bar.volume)}
            for bar in bars
            if start <= bar.timestamp.astimezone(market_tz) < end
        ]

    def is_trading_day(self, trading_day: date) -> bool:
        from alpaca.trading.requests import GetCalendarRequest

        calendar = self._trading_client().get_calendar(
            GetCalendarRequest(start=trading_day, end=trading_day)
        )
        return any(session.date == trading_day for session in calendar)

    def market_sessions(self, start: date, end: date) -> list[tuple[date, datetime]]:
        from alpaca.trading.requests import GetCalendarRequest

        calendar = self._trading_client().get_calendar(GetCalendarRequest(start=start, end=end))
        market_tz = ZoneInfo("America/New_York")
        return [
            (item.date, item.close.replace(tzinfo=market_tz) if item.close.tzinfo is None
             else item.close.astimezone(market_tz))
            for item in calendar
        ]

    def bars_between(self, tickers: list[str], start: datetime, end: datetime) -> dict[str, list[Any]]:
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        response = self._market_data_client().get_stock_bars(
            StockBarsRequest(
                symbol_or_symbols=tickers, start=start, end=end,
                timeframe=TimeFrame.Minute, feed=self._data_feed_value(),
            )
        )
        return response.data

    def market_close_et(self, trading_day: date) -> datetime | None:
        from alpaca.trading.requests import GetCalendarRequest

        calendar = self._trading_client().get_calendar(
            GetCalendarRequest(start=trading_day, end=trading_day)
        )
        session = next((item for item in calendar if item.date == trading_day), None)
        if session is None:
            return None
        close = session.close
        market_tz = ZoneInfo("America/New_York")
        if close.tzinfo is None:
            close = close.replace(tzinfo=market_tz)
        return close.astimezone(market_tz)

    def previous_trading_day(self, trading_day: date) -> date | None:
        from alpaca.trading.requests import GetCalendarRequest

        calendar = self._trading_client().get_calendar(
            GetCalendarRequest(start=trading_day - timedelta(days=14), end=trading_day - timedelta(days=1))
        )
        return max((session.date for session in calendar if session.date < trading_day), default=None)

    def _order_summary(self, order: Any) -> dict[str, Any]:
        summary = {
            "id": str(order.id),
            "client_order_id": order.client_order_id,
            "status": str(order.status),
            "group_role": str(getattr(order, "group_role", "") or "").lower().split(".")[-1],
            "symbol": order.symbol,
            "side": str(order.side).lower().split(".")[-1],
            "qty": str(order.qty or "0"),
            "filled_qty": str(order.filled_qty or "0"),
            "filled_avg_price": str(order.filled_avg_price or "0"),
            "limit_price": str(order.limit_price or ""),
            "stop_price": str(order.stop_price or ""),
        }
        summary["legs"] = [self._order_summary(leg) for leg in (getattr(order, "legs", None) or [])]
        return summary

    def get_order(self, order_id: str | None = None, client_order_id: str | None = None) -> dict[str, Any]:
        client = self._trading_client()
        if client_order_id:
            order = client.get_order_by_client_id(client_order_id)
        else:
            from alpaca.trading.requests import GetOrderByIdRequest

            order = client.get_order_by_id(order_id, GetOrderByIdRequest(nested=True))
        return self._order_summary(order)

    def get_open_orders(self) -> list[dict[str, Any]]:
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest

        orders = self._trading_client().get_orders(
            GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500, nested=True)
        )
        return [self._order_summary(order) for order in orders]

    def get_open_positions(self) -> list[dict[str, str]]:
        return [
            {"symbol": position.symbol, "qty": str(position.qty)}
            for position in self._trading_client().get_all_positions()
            if float(position.qty) != 0
        ]

    def is_fractionable(self, ticker: str) -> bool:
        asset = self._trading_client().get_asset(ticker)
        return bool(getattr(asset, "fractionable", False))

    def submit_limit_buy(
        self,
        ticker: str,
        quantity: float,
        limit_price: float,
        client_order_id: str | None = None,
        extended_hours: bool = False,
        native_stop_price: float | None = None,
    ) -> dict[str, Any]:
        from alpaca.trading.enums import OrderClass, OrderSide, OrderType, TimeInForce
        from alpaca.trading.requests import LimitOrderRequest, StopLossRequest

        order_class = OrderClass.OTO if native_stop_price is not None else None
        order = self._trading_client().submit_order(
            order_data=LimitOrderRequest(
                symbol=ticker,
                qty=quantity,
                side=OrderSide.BUY,
                type=OrderType.LIMIT,
                time_in_force=TimeInForce.DAY,
                limit_price=limit_price,
                extended_hours=extended_hours,
                client_order_id=client_order_id or uuid.uuid4().hex,
                order_class=order_class,
                stop_loss=StopLossRequest(stop_price=native_stop_price) if native_stop_price is not None else None,
            )
        )
        return self._order_summary(order)

    def submit_limit_sell(
        self,
        ticker: str,
        quantity: float,
        limit_price: float,
        client_order_id: str,
        extended_hours: bool = False,
    ) -> dict[str, Any]:
        from alpaca.trading.enums import OrderSide, OrderType, TimeInForce
        from alpaca.trading.requests import LimitOrderRequest

        order = self._trading_client().submit_order(
            order_data=LimitOrderRequest(
                symbol=ticker,
                qty=quantity,
                side=OrderSide.SELL,
                type=OrderType.LIMIT,
                time_in_force=TimeInForce.DAY,
                limit_price=limit_price,
                extended_hours=extended_hours,
                client_order_id=client_order_id,
            )
        )
        return self._order_summary(order)

    def submit_market_sell(self, ticker: str, quantity: float, client_order_id: str) -> dict[str, Any]:
        from alpaca.trading.enums import OrderSide, OrderType, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest

        order = self._trading_client().submit_order(
            order_data=MarketOrderRequest(
                symbol=ticker,
                qty=quantity,
                side=OrderSide.SELL,
                type=OrderType.MARKET,
                time_in_force=TimeInForce.DAY,
                client_order_id=client_order_id,
            )
        )
        return self._order_summary(order)

    def close_position(self, ticker: str) -> dict[str, Any]:
        return self._order_summary(self._trading_client().close_position(ticker))

    def submit_native_stop(
        self, ticker: str, quantity: float, stop_price: float, client_order_id: str
    ) -> dict[str, Any]:
        from alpaca.trading.enums import OrderSide, OrderType, TimeInForce
        from alpaca.trading.requests import StopOrderRequest

        order = self._trading_client().submit_order(
            order_data=StopOrderRequest(
                symbol=ticker,
                qty=quantity,
                side=OrderSide.SELL,
                type=OrderType.STOP,
                time_in_force=TimeInForce.DAY,
                stop_price=stop_price,
                client_order_id=client_order_id,
            )
        )
        return self._order_summary(order)

    def replace_native_stop(self, order_id: str, stop_price: float) -> dict[str, Any]:
        from alpaca.trading.requests import ReplaceOrderRequest

        order = self._trading_client().replace_order_by_id(
            order_id,
            ReplaceOrderRequest(stop_price=stop_price),
        )
        return self._order_summary(order)

    def cancel_order(self, order_id: str) -> None:
        self._trading_client().cancel_order_by_id(order_id)

    def get_position(self, ticker: str) -> dict[str, float] | None:
        positions = self._trading_client().get_all_positions()
        for position in positions:
            if position.symbol == ticker:
                return {
                    "qty": float(position.qty),
                    "avg_entry_price": float(position.avg_entry_price),
                    "market_value": float(position.market_value),
                    "unrealized_pl": float(position.unrealized_pl),
                }
        return None

    def has_open_positions(self) -> bool:
        return bool(self._trading_client().get_all_positions())

    def account_equity(self) -> float:
        return float(self._trading_client().get_account().equity)

    def account_summary(self) -> dict[str, Any]:
        client = self._trading_client()
        account = client.get_account()
        positions = client.get_all_positions()
        cash = float(account.cash)
        equity = float(account.equity)
        last_equity = float(account.last_equity)
        day_pnl = equity - last_equity
        return_pct = day_pnl / last_equity * 100 if last_equity > 0 else 0.0
        assets_value = sum(abs(float(position.market_value)) for position in positions)
        return {
            "connected": True,
            "mode": "Paper",
            "currency": str(account.currency),
            "cash": cash,
            "assets_value": assets_value,
            "equity": equity,
            "last_equity": last_equity,
            "session_pnl": day_pnl,
            "session_return_pct": return_pct,
            "positions": [
                {
                    "ticker": position.symbol,
                    "quantity": float(position.qty),
                    "current_price": float(position.current_price),
                    "market_value": float(position.market_value),
                    "unrealized_pnl": float(position.unrealized_pl),
                    "unrealized_return_pct": float(position.unrealized_plpc) * 100,
                }
                for position in positions
            ],
        }

    def close_all_positions(self, cancel_orders: bool = True) -> dict[str, Any]:
        if not self.config["safety"]["paper_trading_default"]:
            raise RuntimeError("El cierre automático solo está habilitado para Paper Trading.")
        client = self._trading_client()
        responses = client.close_all_positions(cancel_orders=cancel_orders)
        return {
            "submitted": True,
            "paper": True,
            "closed_positions": [
                {"symbol": response.symbol, "status": str(response.status)}
                for response in responses
            ],
        }
