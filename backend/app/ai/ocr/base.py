"""OCRProvider protocol. Nothing here imports a heavy library."""

from typing import Protocol, runtime_checkable


class OCRError(Exception):
    """The provider could not extract text (bad image, engine failure)."""


@runtime_checkable
class OCRProvider(Protocol):
    async def extract_text(self, image_path: str) -> str: ...
