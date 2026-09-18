"""Delta Exchange pending-order monitor for Render Web Service.

Safety default: DRY_RUN=true. The bot only reports when a TP condition is
reached; it does not cancel orders until DRY_RUN=false.

This version adds:
 - a lightweight HTTP health server on Render's PORT so it can run as a Web Service;
- clear handling for Delta API 401/IP-whitelist failures;
- exponential/cooldown backoff so a blocked API does not spam logs/Telegram;
- Telegram token validation (404 is reported as an invalid bot token);
- optional public egress-IP logging to help configure Delta API IP allowlists;
- graceful shutdown and resilient Telegram polling.
"""
import requests
try:
    ip = requests.get('https://api.ipify.org').text
    print(f"CURRENT OUTBOUND IP: {ip}")
except Exception as e:
    print(f"IP fetch error: {e}")
import asyncio
import hashlib
import hmac
import json
import logging
import os
import signal
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Optional
from urllib.parse import urlencode

import aiohttp
from aiohttp import web

LOG = logging.getLogger("delta_monitor")


def env_bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class Config:
    delta_api_key: str
    delta_api_secret: str
    telegram_bot_token: str
    telegram_chat_id: str
    base_url: str
    poll_seconds: int
    request_timeout: int
    dry_run: bool
    telegram_poll_seconds: int
    api_error_backoff_seconds: int
    telegram_error_backoff_seconds: int
    show_egress_ip: bool
    egress_ip_url: str
    port: int
    keep_alive_enabled: bool
    keep_alive_seconds: int
    keep_alive_url: str

    @classmethod
    def from_env(cls) -> "Config":
        missing = [n for n in ("DELTA_API_KEY", "DELTA_API_SECRET") if not os.getenv(n)]
        if missing:
            raise RuntimeError("Missing required environment variables: " + ", ".join(missing))
        return cls(
            delta_api_key=os.environ["DELTA_API_KEY"].strip(),
            delta_api_secret=os.environ["DELTA_API_SECRET"].strip(),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
            base_url=os.getenv("DELTA_BASE_URL", "https://api.india.delta.exchange").rstrip("/"),
            poll_seconds=max(5, env_int("POLL_SECONDS", 15)),
            request_timeout=max(5, env_int("REQUEST_TIMEOUT_SECONDS", 20)),
            dry_run=env_bool("DRY_RUN", True),
            telegram_poll_seconds=max(2, env_int("TELEGRAM_POLL_SECONDS", 3)),
            api_error_backoff_seconds=max(30, env_int("API_ERROR_BACKOFF_SECONDS", 300)),
            telegram_error_backoff_seconds=max(30, env_int("TELEGRAM_ERROR_BACKOFF_SECONDS", 300)),
            show_egress_ip=env_bool("SHOW_EGRESS_IP", True),
            egress_ip_url=os.getenv("EGRESS_IP_URL", "https://api.ipify.org").strip(),
            port=max(1, env_int("PORT", 10000)),
            # Render Free services can spin down after 15 minutes without
            # qualifying inbound traffic. Health checks shown in Render logs
            # are not a reliable way to keep a Free service awake, so make an
            # optional public HTTP request to our own /health endpoint.
            keep_alive_enabled=env_bool("KEEP_ALIVE_ENABLED", True),
            keep_alive_seconds=max(300, env_int("KEEP_ALIVE_SECONDS", 480)),
            keep_alive_url=os.getenv("KEEP_ALIVE_URL", "").strip(),
        )


class DeltaAPIError(RuntimeError):
    def __init__(self, status: int, data: dict[str, Any]):
        self.status = status
        self.data = data
        self.code = str(data.get("error", {}).get("code", "")) if isinstance(data.get("error"), dict) else ""
        self.description = str(data.get("error", {}).get("description", "")) if isinstance(data.get("error"), dict) else str(data.get("message", ""))
        super().__init__(self._message())

    def _message(self) -> str:
        return f"Delta API {self.status}: {self.data}"

    @property
    def ip_not_whitelisted(self) -> bool:
        return self.status == 401 and self.code == "ip_not_whitelisted_for_api_key"


class DeltaClient:
    def __init__(self, cfg: Config, session: aiohttp.ClientSession):
        self.cfg, self.session = cfg, session

    def _headers(self, method: str, path: str, *, query: str = "", body: str = "") -> dict[str, str]:
        timestamp = str(int(time.time()))
        request_path = path + (f"?{query}" if query else "")
        prehash = method.upper() + timestamp + request_path + body
        signature = hmac.new(
            self.cfg.delta_api_secret.encode(), prehash.encode(), hashlib.sha256
        ).hexdigest()
        return {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "api-key": self.cfg.delta_api_key,
            "timestamp": timestamp,
            "signature": signature,
            "User-Agent": "delta-auto-monitor/2.1",
        }

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        body: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        query = urlencode([(k, str(v)) for k, v in (params or {}).items() if v is not None])
        payload = json.dumps(body, separators=(",", ":"), ensure_ascii=False) if body is not None else ""
        headers = self._headers(method, path, query=query, body=payload)
        url = self.cfg.base_url + path + (f"?{query}" if query else "")
        try:
            async with self.session.request(method, url, data=payload or None, headers=headers) as resp:
                text = await resp.text()
                try:
                    data = json.loads(text) if text else {}
                except json.JSONDecodeError:
                    data = {"success": False, "message": text[:1000]}
                if resp.status >= 400 or not data.get("success", False):
                    raise DeltaAPIError(resp.status, data)

                # Explicit connection diagnostics. This makes it immediately
                # visible in Render whether authenticated Delta requests are
                # succeeding, without exposing API keys/secrets.
                if path == "/v2/orders":
                    result = data.get("result") or []
                    count = len(result) if isinstance(result, list) else "unknown"
                    LOG.info("Delta API connected: GET /v2/orders -> HTTP %s | active orders: %s", resp.status, count)
                return data
        except DeltaAPIError:
            raise
        except aiohttp.ClientError as exc:
            raise RuntimeError(f"Delta network error: {exc}") from exc

    async def get_active_orders(self) -> list[dict[str, Any]]:
        data = await self.request("GET", "/v2/orders")
        return data.get("result", []) or []

    async def get_ticker_price(self, symbol: str) -> Optional[Decimal]:
        url = f"{self.cfg.base_url}/v2/tickers/{symbol}"
        try:
            async with self.session.get(
                url,
                headers={"Accept": "application/json", "User-Agent": "delta-auto-monitor/2.1"},
            ) as resp:
                data = await resp.json(content_type=None)
                if resp.status >= 400 or not data.get("success"):
                    raise RuntimeError(f"Ticker error {resp.status}: {data}")
                result = data.get("result") or {}
                return to_decimal(result.get("close") or result.get("last_price") or result.get("mark_price"))
        except aiohttp.ClientError as exc:
            raise RuntimeError(f"Ticker network error: {exc}") from exc

    async def cancel_order(self, order_id: Any, product_id: Any, client_order_id: Any = None) -> dict[str, Any]:
        body: dict[str, Any] = {"id": order_id, "product_id": product_id}
        if client_order_id:
            body["client_order_id"] = client_order_id
        return await self.request("DELETE", "/v2/orders", body=body)


def to_decimal(value: Any) -> Optional[Decimal]:
    if value in (None, "", 0, "0"):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def extract_tp(order: dict[str, Any]) -> Optional[Decimal]:
    candidates: list[Any] = [
        order.get("take_profit_price"),
        order.get("bracket_take_profit_price"),
        order.get("tp_price"),
    ]
    tp = order.get("take_profit")
    if isinstance(tp, dict):
        candidates.extend([tp.get("price"), tp.get("stop_price"), tp.get("limit_price")])
    for value in candidates:
        result = to_decimal(value)
        if result is not None:
            return result
    return None


def should_cancel(order: dict[str, Any], current: Decimal, tp: Decimal) -> bool:
    side = str(order.get("side", "")).lower()
    return current <= tp if side == "sell" else current >= tp


class TelegramClient:
    def __init__(self, cfg: Config, session: aiohttp.ClientSession):
        self.cfg, self.session = cfg, session
        self.offset: Optional[int] = None
        self.validated = False
        self.disabled_reason = ""

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.telegram_bot_token and self.cfg.telegram_chat_id and not self.disabled_reason)

    async def validate(self) -> bool:
        if not self.cfg.telegram_bot_token or not self.cfg.telegram_chat_id:
            self.disabled_reason = "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not configured"
            LOG.warning("Telegram disabled: %s", self.disabled_reason)
            return False
        url = f"https://api.telegram.org/bot{self.cfg.telegram_bot_token}/getMe"
        try:
            async with self.session.get(url) as resp:
                data = await resp.json(content_type=None)
                if resp.status == 404 or not data.get("ok"):
                    self.disabled_reason = "Invalid TELEGRAM_BOT_TOKEN (Telegram returned 404/Not Found)"
                    LOG.error("Telegram configuration error: %s", self.disabled_reason)
                    return False
                if resp.status >= 400:
                    self.disabled_reason = f"Telegram API validation failed ({resp.status})"
                    LOG.error("Telegram configuration error: %s | response=%s", self.disabled_reason, data)
                    return False
                self.validated = True
                bot = (data.get("result") or {}).get("username", "unknown")
                LOG.info("Telegram bot validated: @%s", bot)
                return True
        except (aiohttp.ClientError, json.JSONDecodeError) as exc:
            LOG.warning("Telegram validation network error: %s", exc)
            return False

    async def send(self, text: str) -> bool:
        if not self.enabled:
            return False
        url = f"https://api.telegram.org/bot{self.cfg.telegram_bot_token}/sendMessage"
        payload = {"chat_id": self.cfg.telegram_chat_id, "text": text[:4000]}
        try:
            async with self.session.post(url, json=payload) as resp:
                data = await resp.json(content_type=None)
                if resp.status == 404 or not data.get("ok"):
                    if resp.status == 404:
                        self.disabled_reason = "Invalid TELEGRAM_BOT_TOKEN (Telegram returned 404/Not Found)"
                    LOG.warning("Telegram send failed: HTTP %s | %s", resp.status, data)
                    return False
                if resp.status >= 400:
                    LOG.warning("Telegram send failed: HTTP %s | %s", resp.status, data)
                    return False
                return True
        except (aiohttp.ClientError, json.JSONDecodeError) as exc:
            LOG.warning("Telegram send network error: %s", exc)
            return False

    async def updates(self) -> list[dict[str, Any]]:
        if not self.enabled:
            return []
        params: dict[str, Any] = {"timeout": 0, "allowed_updates": json.dumps(["message"])}
        if self.offset is not None:
            params["offset"] = self.offset
        url = f"https://api.telegram.org/bot{self.cfg.telegram_bot_token}/getUpdates"
        try:
            async with self.session.get(url, params=params) as resp:
                data = await resp.json(content_type=None)
                if resp.status == 404 or not data.get("ok"):
                    if resp.status == 404:
                        self.disabled_reason = "Invalid TELEGRAM_BOT_TOKEN (Telegram returned 404/Not Found)"
                    LOG.warning("Telegram polling failed: HTTP %s | %s", resp.status, data)
                    return []
                result = data.get("result", [])
                if result:
                    self.offset = max(int(x["update_id"]) for x in result) + 1
                return result
        except (aiohttp.ClientError, json.JSONDecodeError) as exc:
            LOG.warning("Telegram polling network error: %s", exc)
            return []


async def health_handler(request: web.Request) -> web.Response:
    return web.json_response({"status": "ok", "service": "delta-monitor"})


async def start_render_server(port: int) -> tuple[web.AppRunner, web.TCPSite]:
    """Bind an HTTP port so Render Web Service can keep the service running."""
    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=port)
    await site.start()
    LOG.info("Render HTTP health server listening on 0.0.0.0:%s", port)
    return runner, site


class Monitor:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.running = True
        self.paused = False
        self.session: Optional[aiohttp.ClientSession] = None
        self.delta: Optional[DeltaClient] = None
        self.telegram: Optional[TelegramClient] = None
        self.last_cancelled: dict[str, float] = {}
        self.last_error_notice: dict[str, float] = {}

    async def notify(self, text: str) -> None:
        LOG.info(text.replace("\n", " | "))
        if self.telegram:
            await self.telegram.send(text)

    async def notify_error_once(self, key: str, text: str, cooldown: int) -> None:
        now = time.time()
        if now - self.last_error_notice.get(key, 0) < cooldown:
            return
        self.last_error_notice[key] = now
        await self.notify(text)

    async def log_egress_ip(self) -> None:
        if not self.cfg.show_egress_ip:
            return
        assert self.session
        try:
            async with self.session.get(self.cfg.egress_ip_url) as resp:
                ip = (await resp.text()).strip()
                if resp.status < 400 and ip:
                    LOG.info("Render outbound public IP appears to be: %s", ip)
                    LOG.info("If Delta IP whitelist is enabled, whitelist this deployment egress IP.")
                else:
                    LOG.warning("Could not determine outbound public IP: HTTP %s", resp.status)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            LOG.warning("Could not determine outbound public IP: %s", exc)

    async def run(self) -> None:
        timeout = aiohttp.ClientTimeout(total=self.cfg.request_timeout)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            self.session = session
            self.delta = DeltaClient(self.cfg, session)
            self.telegram = TelegramClient(self.cfg, session)
            await self.log_egress_ip()
            await self.telegram.validate()

            # Run one authenticated Delta request at startup so Render logs
            # clearly show whether the API key/signature/IP configuration is
            # working before the normal polling loop begins. Do not stop the
            # worker on failure; monitor_loop() will retry with its backoff.
            try:
                startup_orders = await self.delta.get_active_orders()
                LOG.info("Delta API startup check: SUCCESS | active orders: %s", len(startup_orders))
            except DeltaAPIError as exc:
                LOG.error(
                    "Delta API startup check: FAILED | HTTP %s | code=%s | description=%s",
                    exc.status, exc.code or "unknown", exc.description or "unknown",
                )
            except Exception as exc:
                LOG.error("Delta API startup check: FAILED | %s", exc)

            telegram_state = "enabled" if self.telegram.enabled else f"disabled ({self.telegram.disabled_reason})"
            keepalive_url = self.cfg.keep_alive_url or os.getenv("RENDER_EXTERNAL_URL", "").strip()
            keepalive_state = (
                f"enabled every {self.cfg.keep_alive_seconds}s -> "
                f"{keepalive_url.rstrip('/') + '/health' if keepalive_url else 'NO PUBLIC URL'}"
                if self.cfg.keep_alive_enabled
                else "disabled"
            )
            await self.notify(
                f"Delta monitor started. Mode: {'DRY RUN' if self.cfg.dry_run else 'LIVE'} | "
                f"Poll: {self.cfg.poll_seconds}s | Telegram: {telegram_state} | "
                f"Keep-alive: {keepalive_state}"
            )

            # Render Web Services require an HTTP listener. Keep the original
            # Delta/Telegram monitor running and expose a lightweight health
            # endpoint on Render's assigned PORT.
            web_runner, _web_site = await start_render_server(self.cfg.port)
            try:
                await asyncio.gather(
                    self.monitor_loop(),
                    self.telegram_loop(),
                    self.keep_alive_loop(),
                )
            finally:
                await web_runner.cleanup()

    async def monitor_loop(self) -> None:
        assert self.delta
        while self.running:
            try:
                if self.paused:
                    await asyncio.sleep(self.cfg.poll_seconds)
                    continue
                orders = await self.delta.get_active_orders()
                for order in orders:
                    await self.process_order(order)
            except DeltaAPIError as exc:
                if exc.ip_not_whitelisted:
                    message = (
                        "⚠️ Delta API IP whitelist blocked the Render server.\n"
                        f"Delta response: {exc.description or exc.code}\n"
                        "Check the Render outbound IP shown near startup and add it to the Delta API key whitelist.\n"
                        f"Retrying in {self.cfg.api_error_backoff_seconds}s."
                    )
                    LOG.error(message.replace("\n", " | "))
                    await self.notify_error_once("delta_ip_whitelist", message, self.cfg.api_error_backoff_seconds)
                    await asyncio.sleep(self.cfg.api_error_backoff_seconds)
                    continue
                message = f"⚠️ Delta API error (HTTP {exc.status}). Retrying in {self.cfg.api_error_backoff_seconds}s."
                LOG.error("%s | %s", message, exc.data)
                await self.notify_error_once("delta_api", message, self.cfg.api_error_backoff_seconds)
                await asyncio.sleep(self.cfg.api_error_backoff_seconds)
                continue
            except Exception as exc:
                LOG.exception("Monitor cycle failed: %s", exc)
                await self.notify_error_once("monitor", f"⚠️ Delta monitor error: {exc}", self.cfg.api_error_backoff_seconds)
            await asyncio.sleep(self.cfg.poll_seconds)

    async def process_order(self, order: dict[str, Any]) -> None:
        assert self.delta
        state = str(order.get("state", "")).lower()
        if state not in {"open", "pending", "pending_open"}:
            return
        order_id = order.get("id")
        product_id = order.get("product_id")
        symbol = order.get("product_symbol") or order.get("symbol")
        tp = extract_tp(order)
        if not order_id or not product_id or not symbol or tp is None:
            return
        current = await self.delta.get_ticker_price(str(symbol))
        if current is None or not should_cancel(order, current, tp):
            return
        key = str(order_id)
        if time.time() - self.last_cancelled.get(key, 0) < 60:
            return
        self.last_cancelled[key] = time.time()
        mode = "DRY RUN - NOT CANCELLED" if self.cfg.dry_run else "LIVE - CANCELLED"
        if not self.cfg.dry_run:
            await self.delta.cancel_order(order_id, product_id, order.get("client_order_id"))
        await self.notify(
            f"🎯 TP condition reached\nSymbol: {symbol}\nOrder ID: {order_id}\n"
            f"Side: {order.get('side')}\nTP: {tp}\nCurrent: {current}\nResult: {mode}"
        )

    async def telegram_loop(self) -> None:
        assert self.telegram
        while self.running:
            try:
                for update in await self.telegram.updates():
                    msg = update.get("message") or {}
                    if str((msg.get("chat") or {}).get("id")) != self.cfg.telegram_chat_id:
                        continue
                    text = str(msg.get("text") or "").strip().lower()
                    if text == "/status":
                        await self.telegram.send(
                            f"Status: {'PAUSED' if self.paused else 'RUNNING'} | "
                            f"Mode: {'DRY RUN' if self.cfg.dry_run else 'LIVE'}"
                        )
                    elif text == "/pause":
                        self.paused = True
                        await self.telegram.send("⏸ Monitor paused")
                    elif text == "/resume":
                        self.paused = False
                        await self.telegram.send("▶️ Monitor resumed")
                    elif text == "/help":
                        await self.telegram.send("Commands: /status /pause /resume /help")
            except Exception as exc:
                LOG.warning("Telegram polling loop error: %s", exc)
            await asyncio.sleep(self.cfg.telegram_poll_seconds)

    async def keep_alive_loop(self) -> None:
        """Send periodic public HTTP traffic to prevent Render Free idling.

        KEEP_ALIVE_URL can be set explicitly. Otherwise Render's
        RENDER_EXTERNAL_URL is used automatically. The request is made to
        /health and does not touch Delta or Telegram.
        """
        if not self.cfg.keep_alive_enabled:
            LOG.info("Render keep-alive disabled by KEEP_ALIVE_ENABLED=false")
            return

        base_url = self.cfg.keep_alive_url or os.getenv("RENDER_EXTERNAL_URL", "").strip()
        if not base_url:
            LOG.warning(
                "Render keep-alive is enabled but no public URL is available. "
                "Set KEEP_ALIVE_URL=https://<your-service>.onrender.com"
            )
            return

        health_url = base_url.rstrip("/") + "/health"
        timeout = aiohttp.ClientTimeout(total=min(self.cfg.request_timeout, 15))

        # Start after a short delay so the HTTP server is fully listening.
        await asyncio.sleep(30)

        while self.running:
            try:
                assert self.session
                async with self.session.get(
                    health_url,
                    timeout=timeout,
                    headers={"User-Agent": "delta-monitor-keepalive/1.0"},
                ) as resp:
                    await resp.read()
                    if 200 <= resp.status < 300:
                        LOG.info("Render keep-alive OK: %s -> HTTP %s", health_url, resp.status)
                    else:
                        LOG.warning("Render keep-alive returned HTTP %s: %s", resp.status, health_url)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                LOG.warning("Render keep-alive failed: %s", exc)
            except Exception as exc:
                LOG.exception("Render keep-alive unexpected error: %s", exc)

            await asyncio.sleep(self.cfg.keep_alive_seconds)

    def stop(self) -> None:
        self.running = False


async def main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    cfg = Config.from_env()
    monitor = Monitor(cfg)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, monitor.stop)
        except (NotImplementedError, RuntimeError):
            pass
    await monitor.run()


if __name__ == "__main__":
    asyncio.run(main())
