"""Knowledge lifecycle and scoped evidence/memory routes."""
import asyncio
from fastapi import APIRouter, Request
from servora.knowledge.service import DocumentSpec
from servora.state.store import Forbidden
from api.common import service, scope_for, operator_for
router = APIRouter()

def verified_scope(request, run_id):
    scope = service(request).store.load(run_id, scope_for(request, run_id)).scope
    if not scope.customer_id:
        raise Forbidden("verified customer required")
    return scope

@router.post("/knowledge/documents")
async def ingest_knowledge(body: DocumentSpec, request: Request):
    job = await asyncio.to_thread(
        service(request).knowledge.ingest, operator_for(request), body
    )
    return {"job_id": job}

@router.get("/knowledge/documents")
async def list_knowledge(request: Request):
    return await asyncio.to_thread(
        service(request).knowledge.list_documents, operator_for(request)
    )

@router.get("/knowledge/jobs/{job_id}")
async def knowledge_job(job_id: str, request: Request):
    return await asyncio.to_thread(
        service(request).knowledge.job, operator_for(request), job_id
    )

@router.post("/knowledge/jobs/{job_id}/retry")
async def retry_knowledge(job_id: str, request: Request):
    await asyncio.to_thread(service(request).knowledge.retry, operator_for(request), job_id)
    return await knowledge_job(job_id, request)

@router.post("/knowledge/documents/{doc_id}/{version}/publish")
async def publish_knowledge(
    doc_id: str, version: str, body: dict, request: Request
):
    await asyncio.to_thread(
        service(request).knowledge.publish,
        operator_for(request),
        doc_id,
        version,
        body.get("expected_current"),
    )
    return {"status": "published"}

@router.post("/knowledge/documents/{doc_id}/{version}/retire")
async def retire_knowledge(doc_id: str, version: str, request: Request):
    await asyncio.to_thread(
        service(request).knowledge.retire, operator_for(request), doc_id, version
    )
    return {"status": "retired"}

@router.post("/knowledge/rebuild")
async def rebuild_knowledge(request: Request):
    return await asyncio.to_thread(service(request).knowledge.rebuild, operator_for(request))

@router.post("/runs/{run_id}/evidence/read")
async def read_evidence(run_id: str, body: dict, request: Request):
    scope = service(request).store.load(run_id, scope_for(request, run_id)).scope
    return await asyncio.to_thread(service(request).knowledge.read_evidence, scope, body)

@router.get("/runs/{run_id}/memories")
async def list_memories(run_id: str, request: Request):
    return {
        "items": await asyncio.to_thread(
            service(request).memory.search, verified_scope(request, run_id), ""
        )
    }

@router.delete("/runs/{run_id}/memories/{memory_id}")
async def forget_memory(run_id: str, memory_id: str, request: Request):
    await asyncio.to_thread(
        service(request).memory.forget, verified_scope(request, run_id), memory_id
    )
    return {"status": "forgotten"}
