from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass
class VerificationResult:
    ok: bool
    status: str  # verified|pending|rejected|mock_verified
    provider: str
    detail: dict[str, Any]


class VerificationProvider(Protocol):
    name: str

    async def verify_document(self, *, doc_type: str, file_path: str, metadata: dict[str, Any] | None = None) -> VerificationResult: ...
    async def verify_room_photo(self, *, room_tag: str, file_path: str, metadata: dict[str, Any] | None = None) -> VerificationResult: ...
    async def verify_video(self, *, file_path: str, metadata: dict[str, Any] | None = None) -> VerificationResult: ...


class LocalMockVerificationProvider:
    name = "local_mock"

    async def verify_document(self, *, doc_type: str, file_path: str, metadata: dict[str, Any] | None = None) -> VerificationResult:
        return VerificationResult(ok=True, status="mock_verified", provider=self.name, detail={"doc_type": doc_type, "file_path": file_path, **(metadata or {})})

    async def verify_room_photo(self, *, room_tag: str, file_path: str, metadata: dict[str, Any] | None = None) -> VerificationResult:
        return VerificationResult(ok=True, status="mock_verified", provider=self.name, detail={"room_tag": room_tag, "file_path": file_path, **(metadata or {})})

    async def verify_video(self, *, file_path: str, metadata: dict[str, Any] | None = None) -> VerificationResult:
        return VerificationResult(ok=True, status="mock_verified", provider=self.name, detail={"file_path": file_path, **(metadata or {})})


def get_verification_provider() -> VerificationProvider:
    # Pluggable: swap LocalMockVerificationProvider with Beowned's real service later.
    return LocalMockVerificationProvider()
