"""Deterministic OCR provider for tests and local dev. No model, no image decoding."""

DEFAULT_TEXT = "MOCK STORE\nTotal 250.00\n05/12/2025"


class MockOCRProvider:
    """Returns canned text.

    ``responses`` maps a substring of the image path to the text returned; the
    first matching key wins, otherwise ``default``. A value that is an
    Exception is raised. Every call is recorded in ``calls`` (the paths).
    """

    def __init__(self, default: str = DEFAULT_TEXT, responses: dict | None = None) -> None:
        self.default = default
        self.responses = dict(responses or {})
        self.calls: list[str] = []

    async def extract_text(self, image_path: str) -> str:
        self.calls.append(image_path)
        for key, value in self.responses.items():
            if key in image_path:
                if isinstance(value, Exception):
                    raise value
                return value
        return self.default
