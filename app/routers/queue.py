from typing import Literal

from fastapi import APIRouter, Response
from pydantic import BaseModel, ConfigDict, Field

from app.dependencies import Processor
from app.models.queue import EnqueueRequest, PriorityRequest
from app.models.preferences import WorkerSettings


router = APIRouter(prefix="/api/queue", tags=["Queue"])


@router.get("")
def queue(processor: Processor) -> dict:
    return processor.get_queue()


@router.post("", status_code=201)
def enqueue(processor: Processor, payload: EnqueueRequest) -> dict:
    return processor.queue_encode(payload)


@router.get("/workers")
def workers(processor: Processor) -> dict:
    return processor.get_worker_controls()


@router.put("/workers/settings")
def worker_settings(processor: Processor, payload: WorkerSettings) -> dict:
    return processor.update_worker_controls(payload)


@router.post("/workers/pause-all")
def pause_all(processor: Processor) -> dict:
    return processor.pause_all_workers()


@router.post("/workers/resume-all")
def resume_all(processor: Processor) -> dict:
    return processor.resume_all_workers()


@router.post("/workers/stop-all")
def stop_all(processor: Processor) -> dict:
    return processor.pause_all_workers(stop_active=True)


@router.post("/workers/{backend}/pause")
def pause_worker(processor: Processor, backend: Literal["cpu", "gpu", "remux"]) -> dict:
    return processor.pause_worker(backend)


@router.post("/workers/{backend}/resume")
def resume_worker(processor: Processor, backend: Literal["cpu", "gpu", "remux"]) -> dict:
    return processor.resume_worker(backend)


@router.post("/workers/{backend}/stop-active", status_code=202)
def stop_active_worker(processor: Processor, backend: Literal["cpu", "gpu", "remux"]) -> dict:
    return {"stopping": processor.stop_active_worker(backend)}


@router.delete("/history/{job_id}", status_code=204)
def delete_history(processor: Processor, job_id: str) -> Response:
    processor.delete_history_job(job_id)
    return Response(status_code=204)


@router.delete("/{job_id}", status_code=204)
def remove(processor: Processor, job_id: str) -> Response:
    processor.remove_queued_job(job_id)
    return Response(status_code=204)


@router.patch("/{job_id}/priority", status_code=204)
def priority(processor: Processor, job_id: str, payload: PriorityRequest) -> Response:
    processor.prioritize_job(job_id, payload.priority)
    return Response(status_code=204)


@router.post("/{job_id}/move-next", status_code=204)
def move_next(processor: Processor, job_id: str) -> Response:
    processor.move_job_next(job_id)
    return Response(status_code=204)


@router.post("/{job_id}/replace-source", status_code=201)
def replace_source(processor: Processor, job_id: str) -> dict:
    return processor.replace_with_kept_output(job_id)


class CompareRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    count: int = Field(default=6, ge=1, le=20)


@router.post("/{job_id}/compare", status_code=202)
def compare(processor: Processor, job_id: str, payload: CompareRequest | None = None) -> dict:
    return processor.compare_output(job_id, (payload or CompareRequest()).count)


class BenchmarkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    seconds: float = Field(ge=5, le=600)


@router.post("/{job_id}/benchmark", status_code=202)
def benchmark(processor: Processor, job_id: str, payload: BenchmarkRequest) -> dict:
    return processor.benchmark_output(job_id, payload.seconds)


@router.get("/analysis/status")
def analysis_status(processor: Processor) -> dict:
    return processor.get_analysis_status()


@router.post("/{job_id}/skip", status_code=204)
def skip(processor: Processor, job_id: str) -> Response:
    processor.stop_job(job_id)
    return Response(status_code=204)
