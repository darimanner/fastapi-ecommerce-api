from taskiq import TaskiqEvents, TaskiqScheduler, TaskiqState
from taskiq.schedule_sources import LabelScheduleSource
from taskiq_redis import RedisStreamBroker

from ecommerce.config.settings import settings
from ecommerce.core.db.sessions import engine
from ecommerce.core.observability.logging import setup_logging

# Only the worker and scheduler processes import this; the API never starts a broker.
# maxlen: taskiq-redis only XACKs and never deletes entries, so the stream would grow.
broker = RedisStreamBroker(url=str(settings.redis.url), maxlen=1000)
scheduler = TaskiqScheduler(broker, sources=[LabelScheduleSource(broker)])


@broker.on_event(TaskiqEvents.WORKER_STARTUP)
async def on_startup(_: TaskiqState) -> None:
    setup_logging(settings.logger.level, debug=settings.logger.debug)


@broker.on_event(TaskiqEvents.WORKER_SHUTDOWN)
async def on_shutdown(_: TaskiqState) -> None:
    await engine.dispose()
