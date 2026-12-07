from taskiq import TaskiqEvents, TaskiqScheduler, TaskiqState
from taskiq.schedule_sources import LabelScheduleSource
from taskiq_redis import RedisStreamBroker

from ecommerce.config.settings import settings
from ecommerce.core.db.sessions import engine
from ecommerce.core.observability.logging import setup_logging
from ecommerce.core.observability.telemetry import start_telemetry

# Only the worker and scheduler processes import this; the API never starts a broker.
# maxlen: taskiq-redis only XACKs and never deletes entries, so the stream would grow.
broker = RedisStreamBroker(url=str(settings.redis.url), maxlen=1000)
scheduler = TaskiqScheduler(broker, sources=[LabelScheduleSource(broker)])


@broker.on_event(TaskiqEvents.WORKER_STARTUP)
async def on_startup(state: TaskiqState) -> None:
    setup_logging(
        settings.logger.level,
        debug=settings.logger.debug,
        export_logs=settings.telemetry.endpoint is not None,
    )
    state.telemetry = start_telemetry(f"{settings.app.name}-worker")


@broker.on_event(TaskiqEvents.WORKER_SHUTDOWN)
async def on_shutdown(state: TaskiqState) -> None:
    await engine.dispose()
    if state.telemetry:
        state.telemetry.shutdown()
