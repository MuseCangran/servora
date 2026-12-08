import asyncio, os, sys
from pathlib import Path
from servora.application.service import ApplicationService
from servora.application.jobs import Jobs

async def main():
    service=ApplicationService(Path(sys.argv[1]))
    if len(sys.argv)>2 and sys.argv[2]=='crash':
        backend=service.backend
        class CrashAfterCommit:
            async def execute(self,call):
                result=await backend.execute(call)
                if call.name=='cancel_order':os._exit(73)
                return result
        service.backend=CrashAfterCommit()
    jobs=Jobs(service)
    with service.store.db() as db:
        ids=[r[0] for r in db.execute("SELECT id FROM delivery_jobs WHERE status IN ('queued','running') ORDER BY created")]
    for id_ in ids:await jobs.execute(id_)

asyncio.run(main())
