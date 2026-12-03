"""Control cadence must not double as a message delivery deadline."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import celery.worker.request as worker_request

from app.tasks.celery_app import celery_app, QUEUE_MTF_CONTROL


def test_control_tick_survives_delivery_jitter_but_still_expires(monkeypatch):
    schedule = celery_app.conf.beat_schedule['mtf_live_control']
    assert schedule['schedule'] == 1.0
    assert schedule['options']['queue'] == QUEUE_MTF_CONTROL
    expiry = schedule['options']['expires']
    issued = datetime(2026, 12, 3, 21, 30, tzinfo=timezone.utc)
    task_id = str(uuid4())
    message = celery_app.amqp.create_task_message(
        task_id, schedule['task'], expires=expiry, now=issued)
    request = worker_request.Request(
        SimpleNamespace(headers=message.headers, body=message.body,
                        delivery_info={}, properties=message.properties),
        decoded=True, app=celery_app, task=SimpleNamespace(ignore_result=True))

    class Clock:
        value = issued + timedelta(seconds=2)

        @classmethod
        def now(cls, tz=None):
            return cls.value

    monkeypatch.setattr(worker_request, 'datetime', Clock)
    try:
        # The previous one-second expiry revokes this real Celery request.
        assert not request.maybe_expire()
        assert task_id not in worker_request.revoked_tasks
        assert request.eta is None  # Grace does not defer execution.
        Clock.value = issued + timedelta(seconds=expiry + 1)
        assert request.maybe_expire()
    finally:
        worker_request.revoked_tasks.discard(task_id)
