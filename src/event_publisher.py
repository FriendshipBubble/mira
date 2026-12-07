"""Non-blocking publisher that forwards Discord events to RabbitMQ for backend_2_0.

Callers only append to a bounded in-memory buffer; a single background task
publishes to the broker and reconnects on failure, so a slow or unavailable
RabbitMQ never blocks the Discord event loop.
"""

import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime

import aio_pika

logger = logging.getLogger(__name__)

# Topology contract shared with backend_2_0/src/worker/topology.py; keep both in sync.
EXCHANGE_NAME = "bubble.events"
QUEUE_NAME = "discord.events"
ROUTING_PATTERN = "discord.#"
DEAD_LETTER_EXCHANGE_NAME = "bubble.events.dlx"
DEAD_LETTER_QUEUE_NAME = "discord.events.dead"
EVENT_VERSION = 1


async def declare_topology(channel: aio_pika.abc.AbstractChannel) -> aio_pika.abc.AbstractExchange:
    # Declared on both sides so events are retained even before the worker first starts.
    dead_letter_exchange = await channel.declare_exchange(
        DEAD_LETTER_EXCHANGE_NAME, aio_pika.ExchangeType.FANOUT, durable=True
    )
    dead_letter_queue = await channel.declare_queue(DEAD_LETTER_QUEUE_NAME, durable=True)
    await dead_letter_queue.bind(dead_letter_exchange)

    exchange = await channel.declare_exchange(EXCHANGE_NAME, aio_pika.ExchangeType.TOPIC, durable=True)
    queue = await channel.declare_queue(
        QUEUE_NAME, durable=True, arguments={"x-dead-letter-exchange": DEAD_LETTER_EXCHANGE_NAME}
    )
    await queue.bind(exchange, routing_key=ROUTING_PATTERN)
    return exchange


def build_event(event_type: str, data: dict) -> dict:
    return {
        "event_id": str(uuid.uuid4()),
        "type": event_type,
        "version": EVENT_VERSION,
        "published_at": datetime.now(UTC).isoformat(),
        "data": data,
    }


class EventPublisher:
    def __init__(self, url: str, *, buffer_size: int = 10000, max_backoff: float = 30.0):
        self._url = url
        self._buffer: asyncio.Queue[tuple[str, bytes]] = asyncio.Queue(maxsize=buffer_size)
        self._max_backoff = max_backoff
        self._task: asyncio.Task | None = None
        self.dropped = 0

    @property
    def buffered(self) -> int:
        return self._buffer.qsize()

    def publish(self, event_type: str, data: dict) -> bool:
        """Queue an event without awaiting the broker. Returns False if the buffer is full."""
        body = json.dumps(build_event(event_type, data), separators=(",", ":"), ensure_ascii=False).encode()
        try:
            self._buffer.put_nowait((f"discord.{event_type}", body))
        except asyncio.QueueFull:
            self.dropped += 1
            # Log the first drop and then every 1000th to avoid flooding logs during an outage.
            if self.dropped % 1000 == 1:
                logger.warning("Message log buffer full; dropped %d event(s) so far", self.dropped)
            return False
        return True

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="rabbitmq-event-publisher")

    async def stop(self, drain_timeout: float = 5.0) -> None:
        if self._task is None:
            return
        try:
            await asyncio.wait_for(self._buffer.join(), timeout=drain_timeout)
        except TimeoutError:
            logger.warning("Stopping publisher with %d unsent event(s)", self._buffer.qsize())
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def _run(self) -> None:
        pending: tuple[str, bytes] | None = None
        attempt = 0
        while True:
            try:
                connection = await aio_pika.connect(self._url)
                async with connection:
                    channel = await connection.channel(publisher_confirms=True)
                    exchange = await declare_topology(channel)
                    logger.info("Connected to RabbitMQ; publishing Discord events to %s", EXCHANGE_NAME)
                    attempt = 0
                    while True:
                        if pending is None:
                            pending = await self._buffer.get()
                        routing_key, body = pending
                        await exchange.publish(
                            aio_pika.Message(
                                body,
                                content_type="application/json",
                                delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                            ),
                            routing_key=routing_key,
                        )
                        pending = None
                        self._buffer.task_done()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                attempt += 1
                delay = min(self._max_backoff, 2 ** min(attempt, 5))
                logger.warning(
                    "RabbitMQ publish failed (%s: %s); retrying in %ss with %d event(s) buffered",
                    type(exc).__name__,
                    exc,
                    delay,
                    self._buffer.qsize() + (pending is not None),
                )
                await asyncio.sleep(delay)
