"""Email parsing: strip HTML (stdlib), extract via the LLM, flag receipt attachments."""

import re
from datetime import datetime
from html.parser import HTMLParser

from app.ai.llm.base import LLMProvider
from app.ai.parsing import LLM_FIELDS_PROMPT, PROMPT_BODY_LIMIT, ParsedTxn, extract_with_llm

_RECEIPT_EXTENSIONS = (".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".heif", ".tif", ".tiff", ".bmp")
_SKIP_TAGS = {"script", "style", "head", "title"}
_BLOCK_TAGS = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "table"}


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def strip_html(text: str) -> str:
    if not re.search(r"<[a-zA-Z!/][^>]*>", text):
        return text
    extractor = _TextExtractor()
    extractor.feed(text)
    extractor.close()
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n", "".join(extractor.parts))).strip()


def is_receipt_attachment(attachment: dict) -> bool:
    content_type = (attachment.get("content_type") or "").lower()
    if content_type == "application/pdf" or content_type.startswith("image/"):
        return True
    return str(attachment.get("filename") or "").lower().endswith(_RECEIPT_EXTENSIONS)


_SYSTEM = "You extract structured transaction data from payment / bank emails."


async def parse_email(
    subject: str, body: str, attachments: list[dict], llm: LLMProvider, received_at: datetime | None = None
) -> ParsedTxn:
    text = strip_html(body)[:PROMPT_BODY_LIMIT]
    # Like the SMS prompt: a date without a year resolves to the year the mail arrived (old imported mail).
    received = f"Received: {received_at.isoformat()}\n" if received_at is not None else ""
    prompt = f"{LLM_FIELDS_PROMPT}\n\n{received}Subject: {subject}\nBody: {text}"
    parsed = await extract_with_llm(llm, prompt, _SYSTEM, raw_text=f"{subject}\n{text}", subject=subject)
    parsed.attachments = attachments
    parsed.has_receipt_attachment = any(is_receipt_attachment(a) for a in attachments)
    return parsed
