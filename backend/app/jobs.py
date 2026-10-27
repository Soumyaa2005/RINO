"""Background jobs. Analysis runs take minutes, so they go to the RQ worker."""

from app.config import get_settings

QUEUE = "rino"


def enqueue_run(run_id: str) -> None:
    settings = get_settings()
    if settings.jobs_inline:
        from app.analysis.pipeline import run_analysis

        run_analysis(run_id)
        return

    from redis import Redis
    from rq import Queue

    queue = Queue(QUEUE, connection=Redis.from_url(settings.redis_url))
    queue.enqueue(
        "app.analysis.pipeline.run_analysis",
        run_id,
        job_timeout=settings.run_timeout_seconds + 300,
        job_id=f"run-{run_id}",
    )
