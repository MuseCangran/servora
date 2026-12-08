"""Standalone durable worker: python -m servora.worker (same env/data as API)."""
import asyncio
from api.servora import create_app

async def main():
    app=create_app(worker_enabled=False)
    async def branches():
        while True:
            await app.state.branches.tick()
            await asyncio.sleep(.2)
    await asyncio.gather(app.state.jobs.serve(),branches())

if __name__=='__main__':
    asyncio.run(main())
