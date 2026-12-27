"""Text of the messages Paisa sends (Phase 24.1). A message never holds a password, an amount, an account or
anything from a transaction or a stored mail: only the person's name, the app link and what happened."""

from html import escape

LINK_LIFETIME = "works once, for 24 hours"


def _page(name: str, paragraphs: list[str], link: str | None = None) -> tuple[str, str]:
    """(text, html) for the same paragraphs; ``link`` is shown on its own line after the first paragraph."""
    text_parts = [f"Hello {name},"]
    html_parts = [f"<p>Hello {escape(name)},</p>"]
    for i, para in enumerate(paragraphs):
        text_parts.append(para)
        html_parts.append(f"<p>{escape(para)}</p>")
        if i == 0 and link:
            text_parts.append(link)
            html_parts.append(f'<p><a href="{escape(link, quote=True)}">{escape(link)}</a></p>')
    return "\n\n".join(text_parts) + "\n", "<!doctype html><html><body>" + "".join(html_parts) + "</body></html>"


def welcome(*, name: str, username: str, invited_by: str, link: str) -> tuple[str, str, str]:
    """(subject, text, html)"""
    text, html = _page(
        name,
        [
            f"{invited_by} set up a Paisa account for you. Open this link to choose your password:",
            f"The link {LINK_LIFETIME}. Your username is {username}.",
        ],
        link,
    )
    return "Your Paisa account", text, html


def reset(*, name: str, username: str, link: str) -> tuple[str, str, str]:
    text, html = _page(
        name,
        [
            "Your Paisa password was reset by an admin. Open this link to choose a new one:",
            f"The link {LINK_LIFETIME}. Your username is {username}.",
            "A reset permanently locks the mail already stored in your Paisa Inbox. Your accounts and transactions stay.",
        ],
        link,
    )
    return "Reset your Paisa password", text, html


def new_sign_in(*, name: str, when: str, device: str, site: str) -> tuple[str, str, str]:
    text, html = _page(
        name,
        [
            f"Your Paisa account was signed in to from a new device: {device}, on {when} (IST).",
            "If this was not you, change your password in Settings and ask your admin to sign out every device.",
            f"Paisa: {site}",
        ],
    )
    return "New sign-in to Paisa", text, html


def passkey_added(*, name: str, passkey_name: str, when: str, site: str) -> tuple[str, str, str]:
    text, html = _page(
        name,
        [
            f"A passkey named {passkey_name} was added to your Paisa account on {when} (IST).",
            "If this was not you, change your password in Settings, remove the passkey there, and ask your admin to sign out every device.",
            f"Paisa: {site}",
        ],
    )
    return "A passkey was added to your Paisa account", text, html
