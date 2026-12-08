"""Parse a raw RFC 822 message with the stdlib. Pure functions: no DB, no network.

Nothing here logs: the content is private.
"""

import re
from dataclasses import dataclass, field
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr
from html.parser import HTMLParser

GMAIL_SENDER = "forwarding-noreply@google.com"
_ATTACHMENT_EXTENSIONS = (".pdf", ".xlsx", ".csv")
_SKIP_TAGS = {"script", "style", "head", "title"}
_BLOCK_TAGS = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table"}
_CODE = re.compile(r"confirmation\s+code\s*:?\s*(\d{4,12})", re.IGNORECASE)
_SUBJECT_CODE = re.compile(r"\(#(\d{4,12})\)")
# Only Gmail's own verification links; anything else (redirects, look-alike hosts) is never offered.
_LINK = re.compile(
    r"https://(?:mail\.google\.com/mail/(?:u/\d+/)?|mail-settings\.google\.com/mail/)vf-[^\s<>\"')\]]+"
)
SNIPPET_LEN = 200


@dataclass
class ParsedMail:
    from_: str = ""
    to: str = ""
    subject: str = ""
    date: str = ""
    message_id: str | None = None
    body: str = ""
    links: list[str] = field(default_factory=list)  # hrefs found in an HTML body
    attachments: list[tuple[str, str, bytes]] = field(default_factory=list)  # (name, content type, bytes)


class _HtmlText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.links: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")
        if tag == "a":
            for name, value in attrs:
                if name == "href" and value:
                    self.links.append(value)

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> tuple[str, list[str]]:
    """Visible text of an HTML document (scripts and styles dropped) and its link targets."""
    extractor = _HtmlText()
    extractor.feed(html)
    extractor.close()
    text = re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n", "".join(extractor.parts))).strip()
    return text, extractor.links


def _part_text(part: EmailMessage) -> str:
    try:
        return part.get_content()
    except Exception:  # noqa: BLE001 — unknown charset or broken encoding: fall back to lossy decoding
        payload = part.get_payload(decode=True) or b""
        return payload.decode("utf-8", errors="replace")


def _header(msg: EmailMessage, name: str) -> str:
    try:
        return str(msg[name] or "")
    except Exception:  # noqa: BLE001 — a malformed header must not lose the whole message
        return ""


def parse_mail(raw: bytes, max_attachment_bytes: int) -> ParsedMail:
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    out = ParsedMail(
        from_=_header(msg, "from"),
        to=_header(msg, "to"),
        subject=_header(msg, "subject"),
        date=_header(msg, "date"),
        message_id=_header(msg, "message-id").strip() or None,
    )
    plain: str | None = None
    html_text: str | None = None
    total = 0
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        try:
            name = part.get_filename()
            disposition = part.get_content_disposition()
        except Exception:  # noqa: BLE001
            name, disposition = None, None
        is_body_type = ctype in ("text/plain", "text/html")
        if is_body_type and not name and disposition != "attachment":
            if ctype == "text/plain" and plain is None:
                plain = _part_text(part)
            elif ctype == "text/html":
                text, links = html_to_text(_part_text(part))
                out.links.extend(links)
                if html_text is None:
                    html_text = text
            continue
        wanted = (
            ctype == "application/pdf"
            or ctype.startswith("image/")
            or (name or "").lower().endswith(_ATTACHMENT_EXTENSIONS)
        )
        if not wanted:
            continue
        # Logos and tracking pixels embedded in an HTML body are not documents.
        if ctype.startswith("image/") and disposition == "inline" and part.get("content-id"):
            continue
        data = part.get_payload(decode=True) or b""
        if not data or total + len(data) > max_attachment_bytes:
            continue
        total += len(data)
        out.attachments.append((name or "attachment", ctype, data))
    out.body = plain if plain is not None and plain.strip() else (html_text or plain or "")
    return out


def is_gmail_confirmation(parsed: ParsedMail) -> bool:
    return (
        parseaddr(parsed.from_)[1].lower() == GMAIL_SENDER
        and "forwarding confirmation" in parsed.subject.lower()
    )


def gmail_confirmation(parsed: ParsedMail) -> dict[str, str | None]:
    """The confirmation code and link Gmail asks the user to use, as far as they can be found."""
    code_match = _CODE.search(parsed.body) or _SUBJECT_CODE.search(parsed.subject)
    found = _LINK.search(parsed.body) or next((m for m in map(_LINK.match, parsed.links) if m), None)
    link = found.group(0).rstrip(".,;") if found else None
    return {"code": code_match.group(1) if code_match else None, "link": link}


def snippet(body: str) -> str:
    return re.sub(r"\s+", " ", body).strip()[:SNIPPET_LEN]
