from pydantic import BaseModel


class OverviewMetricsResponse(BaseModel):
    docs_indexed: int
    chunks_indexed: int
    entities_indexed: int
    relations_indexed: int
    # ``None`` means no qualifying assistant messages have been recorded yet.
    p95_latency_ms: int | None = None
    cache_hit_rate: float | None = None
    unverified_facts_pending: int
