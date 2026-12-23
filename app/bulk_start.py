"""Sequential activation only. Posting cadence remains owned by existing workers."""
import asyncio
import random
import logging

from fastapi import HTTPException

from app.models import SessionLocal, User

START_GAP_MIN = 3.0
START_GAP_MAX = 5.0
_jobs = {}
_tasks = {}


def status(uid, query_type):
    return dict(_jobs.get((uid, query_type), {"active": False, "completed": 0, "total": 0, "failed": 0}))


def start(uid, query_type, ids):
    if status(uid, query_type)["active"]:
        return status(uid, query_type)
    job = {"active": bool(ids), "completed": 0, "total": len(ids), "failed": 0}
    _jobs[(uid, query_type)] = job
    if ids:
        _tasks[(uid, query_type)] = asyncio.create_task(_activate(uid, query_type, ids, job))
    return dict(job)


async def cancel(uid, query_type):
    task = _tasks.get((uid, query_type))
    if task and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    if (uid, query_type) in _jobs:
        _jobs[(uid, query_type)]["active"] = False


async def _activate(uid, query_type, ids, job):
    from app.api import QueryPatch, _get_query, _require_feature, _require_active_license, update_query
    try:
        for index, qid in enumerate(ids):
            if index:
                await asyncio.sleep(random.uniform(START_GAP_MIN, START_GAP_MAX))
            with SessionLocal() as db:
                user = db.get(User, uid)
                if not user or user.is_suspended:
                    break
                # Recheck paid access at each step; a downgrade stops the queue.
                if query_type == 'bypass':
                    _require_feature(db, user, 'allow_bypass')
                else:
                    _require_active_license(db, user)
                try:
                    query = _get_query(db, qid, user)
                    if query.query_type == query_type and query.status != 'active':
                        update_query(qid, QueryPatch(status='active'), user, db)
                except HTTPException:
                    job['failed'] += 1
            job['completed'] += 1
    except asyncio.CancelledError:
        raise
    except HTTPException:
        job['failed'] += 1
    except Exception:
        job['failed'] += 1
        logging.getLogger('autopost').exception('Activation queue stopped for user %s (%s)', uid, query_type)
    finally:
        job['active'] = False
