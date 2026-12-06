"""Background work. Run with `python -m app.jobs`.

Anything urgent is a job. Anything that happens because time passed is a query in the minute tick,
so a crash or a deploy loses nothing: the next tick finds what is due.
"""
import asyncio
import logging
import urllib.request
from datetime import timedelta

import procrastinate

from . import config, conversation, db, gate, handoff, leads, report, winback
from .settings import get_studio

log = logging.getLogger(__name__)
queue = procrastinate.App(connector=procrastinate.PsycopgConnector(conninfo=config.DATABASE_URL, min_size=1, max_size=3))


def enqueue(c, job, lock: str, **args):
    """Queued in the caller's transaction, so a saved message always has a job. Arguments are ids, never message text."""
    job.configure(lock=lock, connection=c).defer(**args)


# Each job runs in a thread, so one slow Claude call never delays someone else's first text.
@queue.task(name="deliver")
async def deliver_job(studio_id: int, message_id: int):
    await asyncio.to_thread(gate.deliver, studio_id, message_id)


@queue.task(name="handle_text")
async def handle_text_job(studio_id: int, message_id: int):
    await asyncio.to_thread(conversation.handle_text, studio_id, message_id)


@queue.periodic(cron="* * * * *")
@queue.task(name="tick", queueing_lock="tick")
async def tick_job(timestamp: int):
    for job in await queue.job_manager.get_stalled_jobs():  # its worker died mid-job
        if job.task_name in ("deliver", "handle_text"):
            await queue.job_manager.retry_job(job)
        else:  # another tick is already due
            await queue.job_manager.finish_job(job, procrastinate.jobs.Status.FAILED, delete_job=True)
    await asyncio.to_thread(tick)


@queue.periodic(cron="17 4 * * *")
@queue.task(name="clean_up")
async def clean_up_job(timestamp: int):
    await queue.job_manager.delete_old_jobs(nb_hours=72, include_failed=True)


def tick():
    with db.system_tx() as c:
        ids = [r["id"] for r in c.execute("select id from studio order by id")]
    healthy = True
    for studio_id in ids:
        for sweep in (messages, conversation.sweep, handoff.sweep, leads.sweep, winback.sweep, report.sweep):
            try:
                studio = get_studio(id=studio_id)
                with db.studio_tx(studio_id) as c:
                    sweep(c, studio)
            except Exception:  # one Studio's bad data must not stop the others
                log.exception("sweep %s.%s failed for studio %s", sweep.__module__, sweep.__name__, studio_id)
                healthy = False
    if healthy and config.HEALTHCHECK_URL:  # no ping for 3 minutes and Healthchecks.io emails the operator
        try:
            urllib.request.urlopen(config.HEALTHCHECK_URL, timeout=5).close()
        except OSError:
            log.warning("heartbeat ping failed")


def messages(c, studio):
    now = db.now()
    for m in c.execute("select id, address from message where status = 'queued' and send_after <= %s and (send_after > created_at or created_at < %s) order by id limit 200",
                       (now, now - timedelta(minutes=1))).fetchall():
        enqueue(c, deliver_job, f"to:{m['address']}", studio_id=studio.id, message_id=m["id"])
    for m in c.execute("select * from message where status = 'sending' and sent_at < %s", (now - timedelta(minutes=5),)).fetchall():
        gate.unknown(c, studio, m)
    for m in c.execute("select id, contact_id from message where direction = 'in' and processed_at is null and created_at between %s and %s",
                       (now - timedelta(minutes=10), now - timedelta(minutes=2))).fetchall():
        enqueue(c, handle_text_job, f"from:{m['contact_id']}", studio_id=studio.id, message_id=m["id"])


async def work(**options):
    async with queue.open_async():
        await queue.run_worker_async(concurrency=6, **options)


if __name__ == "__main__":
    # `python -m` would load this file twice, with two queues; importing it by name keeps one.
    logging.basicConfig(level=logging.INFO)
    if config.missing():
        raise SystemExit(f"Missing in .env: {', '.join(config.missing())}")
    from app import jobs
    asyncio.run(jobs.work())
