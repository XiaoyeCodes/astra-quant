"""Latest public spot quotes. Display only, never a candle, fill or portfolio mark."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time

from .market import SYMBOLS, now_ms

LOG = logging.getLogger("astra.studio.quotes")
PUBLIC_WS = "wss://ws.bitget.com/v3/ws/public"
MAX_AGE_MS = 5_000
REST_START_AGE_MS = 2_500
IDLE_SECONDS = 15


def parse_quote(symbol, row, timestamp, source, now):
    """Both v3 feeds use decimal fractions for price24hPcnt. Keep the exchange clock."""
    if symbol not in SYMBOLS or not isinstance(row, dict):
        return None
    if row.get("symbol", symbol) != symbol or row.get("category", "SPOT") != "SPOT":
        return None
    if isinstance(timestamp, bool) or not isinstance(timestamp, (str, int)):
        return None
    try:
        ts = int(timestamp)
        last = float(row["lastPrice"])
        change = float(row["price24hPcnt"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if (not -1500 <= now - ts <= MAX_AGE_MS or not math.isfinite(last) or last <= 0
            or not math.isfinite(change) or change < -1
            or isinstance(row["lastPrice"], bool) or isinstance(row["price24hPcnt"], bool)):
        return None
    return dict(symbol=symbol, last=last, change=change, ts=ts, source=source)


class QuoteHub:
    """One lazy websocket for all local viewers. Reads never wait on the exchange."""

    def __init__(self, feed, enabled=True):
        self.feed = feed
        self.enabled = enabled
        self.latest = {}
        self.stream = None
        self.idle = None
        self.started = 0
        self.pending = {}
        self.retry_at = {}

    def _accept(self, quote):
        if quote:
            symbol = quote["symbol"]
            old = self.latest.get(symbol)
            if not old or quote["ts"] > old["ts"] or (
                    quote["ts"] == old["ts"] and quote["source"] == "ws"):
                self.latest[symbol] = quote

    def _message(self, raw):
        msg = json.loads(raw)
        if not isinstance(msg, dict):
            return
        if msg.get("event") == "error":
            raise ValueError("ticker subscription failed")
        arg, rows = msg.get("arg"), msg.get("data")
        if (not isinstance(arg, dict) or arg.get("instType") != "spot" or arg.get("topic") != "ticker"
                or not isinstance(rows, list) or len(rows) != 1):
            return
        self._accept(parse_quote(arg.get("symbol"), rows[0], msg.get("ts"), "ws", now_ms()))

    async def _listen(self):
        from websockets.asyncio.client import connect

        args = [dict(instType="spot", topic="ticker", symbol=s) for s in SYMBOLS]
        async with connect(PUBLIC_WS, proxy=self.feed.proxy or True, compression=None,
                           open_timeout=8, close_timeout=1, ping_interval=None, max_size=65536) as ws:
            await ws.send(json.dumps(dict(op="subscribe", args=args)))
            ping_at = time.monotonic() + 25
            pong_by = None
            while True:
                now = time.monotonic()
                if now >= ping_at:
                    await ws.send("ping")
                    ping_at, pong_by = now + 25, now + 8
                if pong_by is not None and now >= pong_by:
                    raise TimeoutError("ticker heartbeat missed")
                try:
                    raw = await asyncio.wait_for(ws.recv(), (pong_by or ping_at) - now)
                except asyncio.TimeoutError:
                    continue
                if raw == "pong":
                    pong_by = None
                else:
                    self._message(raw)

    async def _run(self):
        delay = 1
        while True:
            start = time.monotonic()
            try:
                await self._listen()
            except Exception as exc:
                # Never put a proxy URL, subscription payload or remote error body in the log.
                LOG.debug("Ticker stream unavailable (%s)", type(exc).__name__)
            if time.monotonic() - start > 30:
                delay = 1
            await asyncio.sleep(delay)
            delay = min(30, delay * 2)

    async def _fallback(self, symbol):
        try:
            rows = await asyncio.to_thread(self.feed.get, "tickers", symbol=symbol)
            if isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict):
                row = rows[0]
                if row.get("symbol") == symbol and row.get("category") == "SPOT":
                    self._accept(parse_quote(symbol, row, row.get("ts"), "rest", now_ms()))
        except (ValueError, OSError):
            pass

    def _disconnect(self):
        if self.idle:
            self.idle.cancel()
            self.idle = None
        if self.stream:
            self.stream.cancel()
            self.stream = None
        self.latest.clear()

    async def stop(self):
        tasks = [*self.pending.values()]
        if self.stream:
            tasks.append(self.stream)
        self._disconnect()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.pending.clear()
        self.retry_at.clear()
        self.latest.clear()

    def snapshot(self, symbol):
        if symbol not in SYMBOLS:
            raise ValueError("仅支持已开放的现货标的")
        if not self.enabled:
            return dict(symbol=symbol, status="disabled")
        now = time.monotonic()
        if not self.stream or self.stream.done():
            self.started = now
            self.stream = asyncio.create_task(self._run())
        if self.idle:
            self.idle.cancel()
        self.idle = asyncio.get_running_loop().call_later(IDLE_SECONDS, self._disconnect)
        quote = self.latest.get(symbol)
        age = now_ms() - quote["ts"] if quote else None
        fresh = age is not None and -1500 <= age <= MAX_AGE_MS
        # Leave time for REST to answer before a stalled stream reaches the hard expiry.
        # At most one request per symbol, shared even across several tabs.
        if (now - self.started >= 2 and (not fresh or quote["source"] != "ws" or age >= REST_START_AGE_MS)
                and now >= self.retry_at.get(symbol, 0)
                and (symbol not in self.pending or self.pending[symbol].done())):
            self.retry_at[symbol] = now + 1
            self.pending[symbol] = asyncio.create_task(self._fallback(symbol))
        if fresh:
            return dict(status="ok", **quote)
        return dict(symbol=symbol, status="connecting" if now - self.started < 5 and not quote else "stale")
