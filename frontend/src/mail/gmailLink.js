// Only Gmail's own verification links are offered. Mirrors _LINK in backend/app/mail/parsing.py:
// anything else (redirects, look-alike hosts, javascript: URLs) is never shown as a link.
const GMAIL_LINK = /^https:\/\/(?:mail\.google\.com\/mail\/(?:u\/\d+\/)?|mail-settings\.google\.com\/mail\/)vf-[^\s<>"')\]]+$/

export function safeGmailLink(link) {
  return typeof link === 'string' && GMAIL_LINK.test(link) ? link : null
}
