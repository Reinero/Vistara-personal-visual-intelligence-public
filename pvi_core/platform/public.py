from contextlib import AbstractContextManager
from typing import Any, Callable, Protocol


class Transaction(Protocol):
    """Opaque token: only owning SQL adapters may inspect the implementation."""


class Store(Protocol):
    def event_cutoff(self, tx: Transaction) -> int: ...
    def local_user(self, tx: Transaction) -> str: ...
    def audit(self, tx: Transaction, kind: str, identity: str, data: dict) -> int: ...
    def audit_history(self, tx: Transaction, identity: str, kinds: list[str]) -> list[dict]: ...
    def read(self) -> AbstractContextManager[Transaction]: ...
    def write(self) -> AbstractContextManager[Transaction]: ...
    def revision(self, tx: Transaction, name: str = "catalog") -> int: ...
    def bump(self, tx: Transaction, name: str = "catalog") -> int: ...
    def mutate(
        self,
        method: str,
        path: str,
        key: str,
        payload: dict,
        action: Callable[[Transaction], tuple[int, Any]],
        authorize: Callable[[Transaction], Any] | None = None,
    ) -> tuple[int, Any]: ...
    def resolve(
        self, method: str, path: str, key: str, authorize: Callable[[Transaction], Any] | None = None
    ) -> dict: ...
    def replay(
        self,
        method: str,
        path: str,
        key: str,
        payload: dict,
        authorize: Callable[[Transaction], Any] | None = None,
    ) -> tuple[int, Any] | None: ...



def compact_ingest_thumbnails(store, data_dir, **options):
    from pvi_core.platform.adapters.prediction_maintenance import compact_thumbnails

    return compact_thumbnails(store, data_dir, **options)
