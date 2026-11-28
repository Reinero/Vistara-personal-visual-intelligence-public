from typing import Protocol, Sequence


class Encoder(Protocol):
    fingerprint: str
    model_path: str
    dimension: int

    def images(self, images: Sequence[bytes]): ...
    def text(self, value: str): ...


class Embeddings(Protocol):
    def read(self, asset_id: str, fingerprint: str): ...
    def save(self, tx, asset_id: str, encoder: Encoder, vector): ...


class TagPredictor(Protocol):
    """Receives verified immutable image bytes, returns all raw model outputs."""

    def predict(self, raw: bytes) -> Sequence[float]: ...


class PreparedTagPredictor(TagPredictor, Protocol):
    """Local adapters return the evidence for this exact call, never a mutable last-call grant."""

    def predict_with_evidence(self, raw: bytes) -> tuple[Sequence[float], dict | None]: ...
