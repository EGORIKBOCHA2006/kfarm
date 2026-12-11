import json
import logging
import os
from time import monotonic
from urllib.parse import unquote, urlsplit

import amqp

from .db import connect

QUEUE = os.getenv("KFARM_QUEUE", "kfarm.tickets.v1")
LOG = logging.getLogger("kfarm")
_last_success = None


def available():
    last_success = _last_success
    return last_success is not None and monotonic() - last_success < 15


def open_broker():
    url = urlsplit(os.environ["AMQP_URL"])
    if url.scheme != "amqps" and not (url.scheme == "amqp" and (os.getenv("KFARM_LAB") == "1" or os.getenv("KFARM_PRIVATE_STACK") == "1")):
        raise ValueError("AMQPS required")
    settings = None
    if url.scheme == "amqps":
        settings = {"context": {"cafile": os.getenv("AMQP_CA") or None, "check_hostname": True},
                    "server_hostname": url.hostname}
    port = url.port or (5671 if settings else 5672)
    conn = amqp.Connection(host=f"{url.hostname}:{port}", userid=unquote(url.username),
                           password=unquote(url.password), virtual_host=unquote(url.path[1:]) or "/",
                           ssl=settings, connect_timeout=5, read_timeout=5, write_timeout=5,
                           heartbeat=15, confirm_publish=True)
    conn.connect()
    return conn


def publish_and_receive(channel):
    with connect() as db:
        records = db.execute("""
           SELECT o.* FROM outbox o JOIN tickets t ON t.id=o.ticket_id AND t.generation=o.generation
           WHERE o.published_at IS NULL AND o.available_at<=now() AND t.state='publishing'
           ORDER BY o.priority DESC,o.available_at LIMIT 100 FOR UPDATE OF o SKIP LOCKED
        """).fetchall()
        for row in records:
            channel.basic_publish(amqp.Message(json.dumps(row["payload"], ensure_ascii=False),
                delivery_mode=2, priority=row["priority"], content_type="application/json"),
                routing_key=QUEUE, mandatory=True, confirm_timeout=5)
            db.execute("UPDATE outbox SET published_at=clock_timestamp() WHERE ticket_id=%s AND generation=%s",
                       [row["ticket_id"], row["generation"]])
    for _ in range(150):
        message = channel.basic_get(QUEUE)
        if message is None:
            break
        envelope = json.loads(message.body)
        with connect() as db:
            db.execute("""UPDATE tickets t SET state='ready' FROM outbox o
                WHERE o.ticket_id=t.id AND o.generation=t.generation AND t.id=%s AND t.generation=%s
                AND o.payload=%s::jsonb AND t.state='publishing'""",
                [envelope["ticket_id"], envelope["generation"], json.dumps(envelope)])
        channel.basic_ack(message.delivery_tag)
    # Republish after a broker restore that lost a previously confirmed message.
    with connect() as db:
        db.execute("""UPDATE outbox o SET published_at=NULL FROM tickets t
          WHERE t.id=o.ticket_id AND t.generation=o.generation AND t.state='publishing'
          AND o.published_at<now()-interval '30 seconds'""")


def loop(stop):
    global _last_success
    while not stop.is_set():
        connection = None
        try:
            connection = open_broker()
            channel = connection.channel()
            channel.queue_declare(QUEUE, durable=True, auto_delete=False, arguments={"x-max-priority": 2})
            while not stop.is_set():
                publish_and_receive(channel)
                connection.heartbeat_tick()
                _last_success = monotonic()
                stop.wait(0.35)
        except Exception as error:
            _last_success = None
            LOG.warning("broker_unavailable %s", type(error).__name__)
            stop.wait(2)
        finally:
            _last_success = None
            if connection:
                try:
                    connection.close()
                except Exception:
                    pass
