"""
Xiaoyi (华为小艺) platform adapter.

Connects Hermes Agent to Huawei XiaoYi via the OpenClaw A2A protocol over WebSocket.

Protocol summary (from @ynhcj/xiaoyi plugin analysis):
- WebSocket URL: wss://hag.cloud.huawei.com/openclaw/v1/ws/link
- Auth: HMAC-SHA256(SK, timestamp) Base64 → x-sign header; AK → x-access-key; timestamp → x-ts; agentId → x-agent-id
- msgType values: "user_message" (inbound), "agent_response" (outbound)
- JSON-RPC 2.0 inside msgType wrapper: method="message/stream" (streaming), "message/send" (non-stream)
- Streaming: multiple frames with append:true + final:true on last frame
- Heartbeat: application-level ping every 30s + protocol-level ping/pong
- Reconnect: exponential backoff, up to 50 attempts
- High-availability: primary server + backup IP 116.63.174.231

Configuration in config.yaml (or via env vars):
    platforms:
      xiaoyi:
        extra:
          ak: "..."           # Access key, or XIAOYI_AK
          sk: "..."           # Secret key, or XIAOYI_SK
          agent_id: "..."     # Agent ID, or XIAOYI_AGENT_ID
          ws_url: "wss://..." # WebSocket URL, or XIAOYI_WS_URL
          backup_ip: "..."    # Backup server IP, or XIAOYI_BACKUP_IP
"""

from __future__ import annotations

from dataclasses import dataclass
import asyncio
import base64
import hmac
import hashlib
import json
import logging
import os
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

try:
    import websockets
    import websockets.exceptions
    from websockets import State
    WEBSOCKETS_AVAILABLE = True
except ImportError:
    WEBSOCKETS_AVAILABLE = False
    websockets = None  # type: ignore[assignment]
    State = None  # type: ignore[assignment]

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
)

logger = logging.getLogger(__name__)

# ------------------------------------------------------------------
# Constants
# ------------------------------------------------------------------

DEFAULT_WS_URL = "wss://hag.cloud.huawei.com/openclaw/v1/ws/link"
DEFAULT_BACKUP_IP = "116.63.174.231"
BACKUP_PORT = 443

HEARTBEAT_INTERVAL_SECONDS = 30.0
CONNECT_TIMEOUT_SECONDS = 15.0
AUTH_TIMEOUT_SECONDS = 10.0
MAX_RECONNECT_ATTEMPTS = 50
INITIAL_RECONNECT_DELAY_SECONDS = 1.0
MAX_RECONNECT_DELAY_SECONDS = 60.0

# No-reconnect close codes (permanent auth / protocol errors)
NO_RECONNECT_CLOSE_CODES = {4001, 4002, 4003, 4012, 4013, 4014}

# ------------------------------------------------------------------
# Xiaoyi message types
# ------------------------------------------------------------------

class MsgType:
    USER_MESSAGE = "user_message"       # Inbound from XiaoYi platform
    AGENT_RESPONSE = "agent_response"   # Outbound to XiaoYi platform
    STREAM_APPEND = "stream_append"    # Streaming chunk (append)
    STREAM_FINAL = "stream_final"      # Streaming final frame


# ------------------------------------------------------------------
# HMAC-SHA256 signing helpers
# ------------------------------------------------------------------

def compute_sign(sk: str, timestamp: str) -> str:
    """Compute HMAC-SHA256 signature: Base64(HMAC-SHA256(SK, timestamp))."""
    mac = hmac.new(
        sk.encode("utf-8"),
        timestamp.encode("utf-8"),
        hashlib.sha256,
    )
    return base64.b64encode(mac.digest()).decode("utf-8")


def build_auth_headers(ak: str, sk: str, agent_id: str) -> Dict[str, str]:
    """Build the 4 authentication headers required by the OpenClaw protocol."""
    ts = str(int(time.time() * 1000))
    sign = compute_sign(sk, ts)
    return {
        "x-access-key": ak,
        "x-ts": ts,
        "x-sign": sign,
        "x-agent-id": agent_id,
    }


# ------------------------------------------------------------------
# Session source builder helper
# ------------------------------------------------------------------

def _build_source(
    session_id: str,
    user_id: str,
    chat_id: str,
    message_id: str,
    content: str,
    msg_type: str = "user_message",
    metadata: Optional[Dict[str, Any]] = None,
) -> "MessageEvent":
    """Construct a MessageEvent from an inbound Xiaoyi message."""
    from dataclasses import dataclass, replace
    from gateway.session import SessionSource

    source = SessionSource(
        platform=Platform.XIAOYI,
        chat_id=chat_id,
        user_id=user_id,
        thread_id=None,
        message_id=message_id,
        raw_event=metadata or {},
    )

    event = MessageEvent(
        source=source,
        content=content,
        message_type=MessageType.TEXT,
        message_id=message_id,
        session_id=session_id,
    )
    return event


# ------------------------------------------------------------------
# Inbound message parser
# ------------------------------------------------------------------

def parse_inbound_message(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Parse an inbound WebSocket message from XiaoYi.

    The message structure is:
      {
        "msgType": "user_message",
        "body": {
          "sessionId": "...",
          "messageId": "...",
          "timestamp": 1234567890,
          "sender": { "accountId": "...", "name": "..." },
          "content": "..."
        }
      }

    Returns a normalised dict with session_id, message_id, sender_id, sender_name,
    content, or None if the message type is not handled.
    """
    msg_type = raw.get("msgType", "")
    body = raw.get("body", {})

    if msg_type == MsgType.USER_MESSAGE:
        sender = body.get("sender", {})
        return {
            "session_id": body.get("sessionId", ""),
            "message_id": body.get("messageId", ""),
            "sender_id": sender.get("accountId", ""),
            "sender_name": sender.get("name", ""),
            "content": body.get("content", ""),
            "timestamp": body.get("timestamp", 0),
        }
    return None


# ------------------------------------------------------------------
# Outbound message builder
# ------------------------------------------------------------------

def build_outbound_message(
    session_id: str,
    content: str,
    message_id: Optional[str] = None,
    append: bool = False,
    final: bool = True,
) -> Dict[str, Any]:
    """Build an outbound agent_response or stream frame.

    Args:
        session_id: The session to send to.
        content: Text content of the message.
        message_id: Optional message ID for non-streaming sends.
        append: If True, this is a streaming chunk (stream_append).
        final: If True, this is the final frame (stream_final).
    """
    if append and not final:
        msg_type = MsgType.STREAM_APPEND
        method = "message/stream"
    elif append and final:
        msg_type = MsgType.STREAM_FINAL
        method = "message/stream"
    else:
        msg_type = MsgType.AGENT_RESPONSE
        method = "message/send"

    inner = {
        "jsonrpc": "2.0",
        "method": method,
        "params": {
            "sessionId": session_id,
            "content": content,
        },
    }
    if message_id:
        inner["id"] = message_id

    return {
        "msgType": msg_type,
        "body": inner,
    }


# ------------------------------------------------------------------
# XiaoyiAdapter
# ------------------------------------------------------------------

class XiaoyiAdapter(BasePlatformAdapter):
    """Huawei XiaoYi platform adapter using OpenClaw A2A over WebSocket."""

    PLATFORM = Platform.XIAOYI

    # Class-level singleton (like YuanbaoAdapter)
    _active_instance: Optional["XiaoyiAdapter"] = None

    @classmethod
    def get_active(cls) -> Optional["XiaoyiAdapter"]:
        return cls._active_instance

    @classmethod
    def set_active(cls, adapter: Optional["XiaoyiAdapter"]) -> None:
        cls._active_instance = adapter

    def __init__(self, config: PlatformConfig, **kwargs: Any) -> None:
        super().__init__(config, Platform.XIAOYI)

        _extra = config.extra or {}

        # Credentials
        self._ak: str = (_extra.get("ak") or os.getenv("XIAOYI_AK") or "").strip()
        self._sk: str = (_extra.get("sk") or os.getenv("XIAOYI_SK") or "").strip()
        self._agent_id: str = (_extra.get("agent_id") or os.getenv("XIAOYI_AGENT_ID") or "").strip()

        # Endpoints
        self._ws_url: str = (
            _extra.get("ws_url") or os.getenv("XIAOYI_WS_URL") or DEFAULT_WS_URL
        ).strip()
        self._backup_ip: str = (
            _extra.get("backup_ip") or os.getenv("XIAOYI_BACKUP_IP") or DEFAULT_BACKUP_IP
        ).strip()

        # Validate required credentials
        if not self._ak:
            logger.warning("Xiaoyi: XIAOYI_AK not configured")
        if not self._sk:
            logger.warning("Xiaoyi: XIAOYI_SK not configured")
        if not self._agent_id:
            logger.warning("Xiaoyi: XIAOYI_AGENT_ID not configured")

        # Connection state
        self._ws: Optional[Any] = None  # websockets.WebSocketClientProtocol
        self._reader_task: Optional[asyncio.Task] = None
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._reconnect_attempts: int = 0
        self._reconnect_delay: float = INITIAL_RECONNECT_DELAY_SECONDS
        self._should_exit: bool = False

        # Streaming state: session_id → accumulated text
        self._stream_buffer: Dict[str, str] = {}

        # Active instance registration
        if self._ak and self._sk and self._agent_id:
            XiaoyiAdapter.set_active(self)

        # Access policy
        dm_policy = (
            _extra.get("dm_policy") or os.getenv("XIAOYI_DM_POLICY", "open")
        ).strip().lower()
        _dm_allow_from_raw = (
            _extra.get("dm_allow_from") or os.getenv("XIAOYI_DM_ALLOW_FROM", "")
        )
        dm_allow_from = [x.strip() for x in _dm_allow_from_raw.split(",") if x.strip()]

        self._access_policy = AccessPolicy(
            dm_policy=dm_policy,
            dm_allow_from=dm_allow_from,
        )

        # Auto-sethome tracking
        self._auto_sethome_done: bool = False

    # ------------------------------------------------------------------
    # Abstract method implementations
    # ------------------------------------------------------------------

    @property
    def enforces_own_access_policy(self) -> bool:
        """Xiaoyi gates DM access at intake via dm_policy."""
        return True

    async def connect(self) -> bool:
        """Connect to the Xiaoyi WebSocket gateway with authentication."""
        if not WEBSOCKETS_AVAILABLE:
            logger.error("Xiaoyi: websockets library not installed")
            return False

        if not self._ak or not self._sk or not self._agent_id:
            logger.error("Xiaoyi: Missing credentials (ak/sk/agent_id)")
            return False

        self._should_exit = False
        self._reconnect_attempts = 0
        self._reconnect_delay = INITIAL_RECONNECT_DELAY_SECONDS

        return await self._open_connection()

    async def disconnect(self) -> None:
        """Close the WebSocket connection and cancel background tasks."""
        if XiaoyiAdapter._active_instance is self:
            XiaoyiAdapter.set_active(None)

        self._should_exit = True
        self._running = False

        if self._ws:
            try:
                await self._ws.close(code=1000, reason="Hermes disconnect")
            except Exception:
                pass
            self._ws = None

        for task in [self._reader_task, self._heartbeat_task]:
            if task and not task.done():
                task.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=3.0)
                except (asyncio.CancelledError, asyncio.TimeoutError):
                    pass

        self._reader_task = None
        self._heartbeat_task = None

        logger.info("[Xiaoyi] Disconnected")

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Send a text message to a Xiaoyi session (non-streaming).

        For Xiaoyi the chat_id is the session_id.
        """
        if not self._ws or not self._ws.state == State.OPEN:
            return SendResult(success=False, error="Not connected")

        try:
            msg = build_outbound_message(
                session_id=chat_id,
                content=content,
                append=False,
                final=True,
            )
            await self._ws.send(json.dumps(msg, ensure_ascii=False))
            return SendResult(success=True, message_id=chat_id)
        except Exception as e:
            logger.warning("[Xiaoyi] send failed: %s", e)
            return SendResult(success=False, error=str(e))

    async def send_streaming(
        self,
        chat_id: str,
        content: str,
        append: bool = False,
        final: bool = True,
    ) -> SendResult:
        """Send a streaming response frame to a Xiaoyi session."""
        if not self._ws or not self._ws.state == State.OPEN:
            return SendResult(success=False, error="Not connected")

        try:
            msg = build_outbound_message(
                session_id=chat_id,
                content=content,
                append=append,
                final=final,
            )
            await self._ws.send(json.dumps(msg, ensure_ascii=False))
            return SendResult(success=True, message_id=chat_id)
        except Exception as e:
            return SendResult(success=False, error=str(e))

    async def send_typing(self, chat_id: str, metadata: Optional[Dict[str, Any]] = None) -> None:
        """Send typing indicator (no-op for Xiaoyi — no native support)."""
        pass

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        """Return basic chat metadata for a Xiaoyi session."""
        return {"name": f"xiaoyi:{chat_id}", "type": "dm"}

    # ------------------------------------------------------------------
    # Connection management
    # ------------------------------------------------------------------

    async def _open_connection(self) -> bool:
        """Establish the WebSocket connection with auth headers."""
        headers = build_auth_headers(self._ak, self._sk, self._agent_id)

        try:
            self._ws = await asyncio.wait_for(
                websockets.connect(
                    self._ws_url,
                    additional_headers=headers,
                    open_timeout=CONNECT_TIMEOUT_SECONDS,
                    close_timeout=5.0,
                ),
                timeout=CONNECT_TIMEOUT_SECONDS + 2,
            )
        except Exception as e:
            logger.warning("[Xiaoyi] Initial connection failed: %s", e)
            return False

        self._running = True
        self._reconnect_attempts = 0
        self._reconnect_delay = INITIAL_RECONNECT_DELAY_SECONDS

        # Spawn reader and heartbeat tasks
        self._reader_task = asyncio.create_task(self._ws_reader())
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

        logger.info("[Xiaoyi] Connected to %s", self._ws_url)
        return True

    async def _try_backup_connection(self) -> bool:
        """Try connecting to the backup server IP."""
        if not self._backup_ip:
            return False

        # Derive ws:// URL from backup IP (use port 443, wss implied)
        parsed = urlparse(self._ws_url)
        backup_url = f"wss://{self._backup_ip}:{BACKUP_PORT}{parsed.path or '/openclaw/v1/ws/link'}"
        headers = build_auth_headers(self._ak, self._sk, self._agent_id)

        try:
            self._ws = await asyncio.wait_for(
                websockets.connect(
                    backup_url,
                    additional_headers=headers,
                    open_timeout=CONNECT_TIMEOUT_SECONDS,
                    close_timeout=5.0,
                ),
                timeout=CONNECT_TIMEOUT_SECONDS + 2,
            )
            self._running = True
            self._reader_task = asyncio.create_task(self._ws_reader())
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
            logger.info("[Xiaoyi] Connected to backup %s", backup_url)
            return True
        except Exception as e:
            logger.warning("[Xiaoyi] Backup connection failed: %s", e)
            return False

    async def _ws_reader(self) -> None:
        """Read messages from the WebSocket and dispatch to handle_message."""
        while self._running and not self._should_exit:
            try:
                raw = await asyncio.wait_for(
                    self._ws.recv(),
                    timeout=HEARTBEAT_INTERVAL_SECONDS * 2,
                )
            except asyncio.TimeoutError:
                # No message received within 2x heartbeat interval — likely stale connection
                logger.warning("[Xiaoyi] Reader timeout, reconnecting...")
                await self._handle_disconnect()
                break
            except websockets.exceptions.ConnectionClosed:
                logger.warning("[Xiaoyi] Connection closed by server")
                await self._handle_disconnect()
                break
            except Exception as e:
                if self._should_exit:
                    break
                logger.warning("[Xiaoyi] Reader error: %s", e)
                await self._handle_disconnect()
                break

            # Parse and dispatch the message
            try:
                data = json.loads(raw)
                await self._dispatch_inbound(data)
            except json.JSONDecodeError:
                logger.warning("[Xiaoyi] Non-JSON message received: %s", raw[:200])
            except Exception as e:
                logger.warning("[Xiaoyi] Error dispatching message: %s", e)

    async def _heartbeat_loop(self) -> None:
        """Send application-level pings every HEARTBEAT_INTERVAL_SECONDS."""
        while self._running and not self._should_exit:
            await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
            if not self._running or self._should_exit:
                break
            try:
                if self._ws and self._ws.state == State.OPEN:
                    # Application-level heartbeat (platform-specific ping body)
                    ping_body = json.dumps({
                        "msgType": "ping",
                        "body": {"timestamp": int(time.time() * 1000)},
                    })
                    await asyncio.wait_for(
                        self._ws.send(ping_body),
                        timeout=5.0,
                    )
                    logger.debug("[Xiaoyi] Sent ping")
            except Exception as e:
                if not self._should_exit:
                    logger.warning("[Xiaoyi] Heartbeat failed: %s", e)

    async def _handle_disconnect(self) -> None:
        """Handle unexpected disconnection with exponential backoff reconnect."""
        self._running = False

        # Cancel reader/heartbeat tasks
        for task in [self._reader_task, self._heartbeat_task]:
            if task and not task.done():
                task.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=3.0)
                except (asyncio.CancelledError, asyncio.TimeoutError):
                    pass

        if self._should_exit:
            return

        # Check if this is a permanent error
        if self._ws:
            close_code = getattr(self._ws, "close_code", None)
            if close_code in NO_RECONNECT_CLOSE_CODES:
                logger.error(
                    "[Xiaoyi] Permanent close code %s, not reconnecting",
                    close_code,
                )
                return

        # Exponential backoff reconnect
        if self._reconnect_attempts < MAX_RECONNECT_ATTEMPTS:
            self._reconnect_attempts += 1
            delay = min(
                self._reconnect_delay * (2 ** (self._reconnect_attempts - 1)),
                MAX_RECONNECT_DELAY_SECONDS,
            )
            # Add jitter (±20%)
            import random
            delay = delay * (0.8 + random.random() * 0.4)

            logger.info(
                "[Xiaoyi] Reconnecting in %.1fs (attempt %d/%d)",
                delay,
                self._reconnect_attempts,
                MAX_RECONNECT_ATTEMPTS,
            )
            await asyncio.sleep(delay)

            # Try main server first, then backup
            if not await self._open_connection():
                await self._try_backup_connection()
        else:
            logger.error(
                "[Xiaoyi] Max reconnect attempts (%d) reached, giving up",
                MAX_RECONNECT_ATTEMPTS,
            )

    async def _dispatch_inbound(self, data: Dict[str, Any]) -> None:
        """Parse an inbound message and dispatch to the gateway handler."""
        parsed = parse_inbound_message(data)
        if not parsed:
            # Ignore non-user messages (pings, acks, etc.)
            logger.debug("[Xiaoyi] Ignored msgType: %s", data.get("msgType"))
            return

        session_id = parsed["session_id"]
        message_id = parsed["message_id"]
        sender_id = parsed["sender_id"]
        sender_name = parsed["sender_name"]
        content = parsed["content"]

        # Build session source
        source = _build_source(
            session_id=session_id,
            user_id=sender_id or f"xiaoyi:{session_id}",
            chat_id=session_id,
            message_id=message_id,
            content=content,
            metadata=data,
        )

        # Access control
        if not self._check_access(sender_id):
            logger.warning(
                "[Xiaoyi] Rejected message from unauthorized user: %s",
                sender_id,
            )
            return

        # Auto-sethome: first DM becomes the home channel
        if not self._auto_sethome_done:
            self._auto_sethome_done = True
            # Notify gateway runner (via callback set by gateway)
            if hasattr(self, "_on_home_channel_fn") and self._on_home_channel_fn:
                try:
                    await asyncio.get_event_loop().run_in_executor(
                        None,
                        lambda: self._on_home_channel_fn(
                            f"direct:{session_id}", sender_name or sender_id,
                        ),
                    )
                except Exception:
                    pass

        event = MessageEvent(
            source=source,
            content=content,
            message_type=MessageType.TEXT,
            message_id=message_id,
            session_id=session_id,
        )

        # Dispatch to gateway
        if self._message_handler:
            try:
                await self._message_handler(event)
            except Exception as e:
                logger.warning("[Xiaoyi] Error in message handler: %s", e)

    def _check_access(self, user_id: str) -> bool:
        """Check if a user is allowed to interact with the bot."""
        policy = self._access_policy
        if policy.dm_policy == "open":
            return True
        if policy.dm_policy == "allowlist":
            return user_id in policy.dm_allow_from
        # "disabled" or unknown policy
        return False


# ------------------------------------------------------------------
# Access policy helper
# ------------------------------------------------------------------

@dataclass
class AccessPolicy:
    dm_policy: str = "open"
    dm_allow_from: List[str] = None
    group_policy: str = "open"
    group_allow_from: List[str] = None

    def __post_init__(self):
        if self.dm_allow_from is None:
            self.dm_allow_from = []
        if self.group_allow_from is None:
            self.group_allow_from = []


# ------------------------------------------------------------------
# Requirements check
# ------------------------------------------------------------------

def check_xiaoyi_requirements() -> bool:
    """Check if the Xiaoyi adapter's dependencies are available."""
    return WEBSOCKETS_AVAILABLE


# ------------------------------------------------------------------
# Streaming mixin for gateway compatibility
# ------------------------------------------------------------------

# The Xiaoyi adapter supports streaming via send_streaming().
# The gateway's stream consumer will call send() for each chunk when
# streaming is detected from the agent. For now we send as regular messages.


# ------------------------------------------------------------------
# Standalone sender helpers (for send_message_tool.py outside gateway process)
# ------------------------------------------------------------------

def get_active_adapter() -> Optional["XiaoyiAdapter"]:
    """Return the currently active XiaoyiAdapter, or None."""
    return XiaoyiAdapter.get_active()


async def send_xiaoyi_direct(
    adapter: "XiaoyiAdapter",
    chat_id: str,
    message: str,
) -> Dict[str, Any]:
    """Send a message via the live Xiaoyi adapter (gateway-internal use).

    chat_id is the session_id for Xiaoyi.
    """
    try:
        result = await adapter.send(chat_id=chat_id, content=message)
        if result.success:
            return {"success": True, "message_id": result.message_id}
        return {"success": False, "error": result.error or "send failed"}
    except Exception as e:
        return {"success": False, "error": str(e)}
