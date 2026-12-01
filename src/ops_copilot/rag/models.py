from pydantic import BaseModel, Field

from ops_copilot.llm.client import LLMResponse


class DocumentChunk(BaseModel):
    chunk_id: str
    source: str
    heading_path: str
    line_start: int = Field(ge=1)
    line_end: int = Field(ge=1)
    text: str


class RetrievedChunk(BaseModel):
    chunk: DocumentChunk
    bm25_score: float
    vector_score: float
    rrf_score: float
    rank: int = Field(ge=1)


class Citation(BaseModel):
    chunk_id: str
    source: str
    heading_path: str
    line_start: int
    line_end: int
    rrf_score: float


class RAGResponse(BaseModel):
    answer: str
    citations: list[Citation]
    refused: bool
    refusal_reason: str | None = None
    retrieved_chunks: list[RetrievedChunk]
    llm_response: LLMResponse | None = None
    trace_id: str
