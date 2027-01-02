from __future__ import annotations

import asyncio
import base64
import email.utils
import imaplib
import logging
import re
import smtplib
import ssl
import time
import urllib.parse
from datetime import datetime, timezone
from email import policy as email_policy
from email.header import decode_header, make_header
from email.message import EmailMessage, Message
from email.parser import BytesParser
from typing import Any, Dict, Iterable, Mapping, Optional

from kdcube_ai_app.apps.chat.sdk.integrations.email.delivery import HTML_MOST, email_html_to_text
from kdcube_ai_app.apps.chat.sdk.integrations.email.head import HEAD_FIELDS, message_head
from kdcube_ai_app.apps.chat.sdk.integrations.email.imap_body_structure import fetch_header_and_structure

_LOG = logging.getLogger(__name__)


ICLOUD_IMAP_HOST = "imap.mail.me.com"
ICLOUD_IMAP_PORT = 993
ICLOUD_SMTP_HOST = "smtp.mail.me.com"
ICLOUD_SENT_MAILBOX = "Sent Messages"
ICLOUD_SMTP_PORT = 587
# One silent server must not hold a worker thread for good.
IMAP_TIMEOUT_SECONDS = 45
_ATTACHMENT_CANDIDATE_LIMIT = 50
_ATTACHMENT_QUERY = re.compile(r'"(?:[^"\\]|\\.)*"|(?<!\S)has:attachment(?!\S)', re.IGNORECASE)

log = logging.getLogger("kdcube.integrations.email.icloud")


def default_icloud_account_settings() -> Dict[str, Any]:
    return {
        "imap_host": ICLOUD_IMAP_HOST,
        "imap_port": ICLOUD_IMAP_PORT,
        "imap_ssl": True,
        "smtp_host": ICLOUD_SMTP_HOST,
        "smtp_port": ICLOUD_SMTP_PORT,
        "smtp_starttls": True,
        "sent_mailbox": ICLOUD_SENT_MAILBOX,
    }


def _setting(account: Mapping[str, Any], key: str, default: Any) -> Any:
    settings = account.get("settings") if isinstance(account.get("settings"), Mapping) else {}
    return settings.get(key, default)


def _decode_header_value(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        return str(make_header(decode_header(raw))).strip()
    except Exception:
        return raw


class MailRequestInvalid(ValueError):
    """A value the caller sent can't be part of a mail command. The text names no value, so it may be shown and logged."""


def _one_line(value: Any, what: str) -> str:
    """IMAP ends a command at the end of its line, and quoting doesn't change that: a line break inside a value would
    begin a command of the caller's own. No control character belongs into any of these values."""
    text = str(value or "")
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise MailRequestInvalid(f"The {what} must be one line without control characters.")
    return text


def _quote(value: str) -> str:
    cleaned = _one_line(value, "search").replace("\\", "\\\\").replace('"', '\\"')
    return f'"{cleaned}"'


def _unquote(value: str) -> str:
    return re.sub(r"\\(.)", r"\1", value[1:-1])


def _imap_date(raw: str) -> str:
    value = str(raw or "").strip()
    if not value:
        return ""
    for fmt in ("%Y/%m/%d", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(value[:10], fmt)
            return parsed.strftime("%d-%b-%Y")
        except Exception:
            pass
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.strftime("%d-%b-%Y")
    except Exception:
        # Never sent as it came: a date is the one part of a search that stands there without quotes.
        raise MailRequestInvalid("A date in a mail search must look like 2026-12-31.") from None


def _extract_filter(pattern: str, query: str) -> tuple[str, str]:
    match = re.search(pattern, query, flags=re.IGNORECASE)
    if not match:
        return "", query
    value = str(match.group(1) or match.group(2) or "").strip()
    return value, (query[: match.start()] + " " + query[match.end() :]).strip()


def _imap_search_criteria(
    *,
    query: str,
    unread_only: bool,
    from_email: str = "",
    to_email: str = "",
    subject: str = "",
    since: str = "",
    before: str = "",
    text: str = "",
) -> list[str]:
    remaining = str(query or "").strip()
    parsed_from, remaining = _extract_filter(r"\bfrom:(?:\"([^\"]+)\"|(\S+))", remaining)
    parsed_to, remaining = _extract_filter(r"\bto:(?:\"([^\"]+)\"|(\S+))", remaining)
    parsed_subject, remaining = _extract_filter(r"\bsubject:(?:\"([^\"]+)\"|(\S+))", remaining)
    parsed_after, remaining = _extract_filter(r"\b(?:after|since):(?:\"([^\"]+)\"|(\S+))", remaining)
    parsed_before, remaining = _extract_filter(r"\bbefore:(?:\"([^\"]+)\"|(\S+))", remaining)

    criteria: list[str] = ["UNSEEN" if unread_only else "ALL"]
    sender = str(from_email or parsed_from or "").strip()
    recipient = str(to_email or parsed_to or "").strip()
    subject_value = str(subject or parsed_subject or "").strip()
    since_value = str(since or parsed_after or "").strip()
    before_value = str(before or parsed_before or "").strip()
    text_value = str(text or remaining or "").strip()
    if sender:
        criteria.extend(["FROM", _quote(sender)])
    if recipient:
        criteria.extend(["TO", _quote(recipient)])
    if subject_value:
        criteria.extend(["SUBJECT", _quote(subject_value)])
    if since_value:
        criteria.extend(["SINCE", _imap_date(since_value)])
    if before_value:
        criteria.extend(["BEFORE", _imap_date(before_value)])
    if text_value:
        criteria.extend(["TEXT", _quote(text_value[:200])])
    return criteria


def _message_id(*, mailbox: str, uid: str) -> str:
    encoded_mailbox = base64.urlsafe_b64encode(str(mailbox or "INBOX").encode("utf-8")).decode("ascii").rstrip("=")
    return f"imap:{encoded_mailbox}:{str(uid or '').strip()}"


def _mailbox_utf7(name: str) -> str:
    """A mailbox name with letters outside English as IMAP writes it (RFC 3501, 5.1.3): ``Entw&APw-rfe``."""
    def wide(match: "re.Match[str]") -> str:
        encoded = base64.b64encode(match.group(0).encode("utf-16-be")).decode("ascii")
        return "&" + encoded.rstrip("=").replace("/", ",") + "-"

    return re.sub(r"[^\x20-\x7e]+", wide, name.replace("&", "&-"))


def imap_mailbox_arg(mailbox: str) -> str:
    """IMAP wants mailbox names with spaces or specials quoted (``"Sent
    Messages"``); imaplib passes the argument through verbatim, so an
    unquoted name makes the server answer ``BAD Parse Error``."""
    name = _one_line(mailbox, "mailbox name") or "INBOX"
    if len(name) > 2 and name.startswith('"') and name.endswith('"'):
        name = _unquote(name)  # quoted again below, so that nothing can stand behind a second quote
    if not name.isascii():
        name = _mailbox_utf7(name)
    if re.search(r'[\s"(){}%*\\]', name):
        return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return name


def _parse_message_id(raw: str, *, default_mailbox: str) -> tuple[str, str]:
    value = str(raw or "").strip()
    if value.startswith("imap:"):
        try:
            _, encoded_mailbox, uid = value.split(":", 2)
            padded = encoded_mailbox + ("=" * (-len(encoded_mailbox) % 4))
            mailbox = base64.b64decode(padded, altchars=b"-_", validate=True).decode("utf-8")
        except ValueError:
            raise MailRequestInvalid("This message id isn't one of this mailbox's search.") from None
    else:
        mailbox, uid = "", value
    # A number, nothing else: it stands in the command without quotes.
    if not re.fullmatch(r"[0-9]{1,10}", uid):
        raise MailRequestInvalid("This message id isn't one of this mailbox's search.")
    return mailbox or default_mailbox or "INBOX", uid


def _imap_credentials(store: Any, account: Mapping[str, Any], tokens: Mapping[str, Any]) -> Dict[str, Any]:
    username = str(tokens.get("username") or account.get("email") or "").strip()
    password = str(tokens.get("password") or tokens.get("app_password") or "").strip()
    if not username or not password:
        return {
            "ok": False,
            "error": {
                "code": "icloud_account_not_connected",
                "message": "iCloud account is missing username or app-specific password.",
                "category": "user_action_required",
                "user_action_required": True,
                "provider": "icloud",
            },
        }
    return {
        "ok": True,
        "username": username,
        "password": password,
        "imap_host": str(_setting(account, "imap_host", ICLOUD_IMAP_HOST) or ICLOUD_IMAP_HOST),
        "imap_port": int(_setting(account, "imap_port", ICLOUD_IMAP_PORT) or ICLOUD_IMAP_PORT),
        "smtp_host": str(_setting(account, "smtp_host", ICLOUD_SMTP_HOST) or ICLOUD_SMTP_HOST),
        "smtp_port": int(_setting(account, "smtp_port", ICLOUD_SMTP_PORT) or ICLOUD_SMTP_PORT),
        "smtp_starttls": bool(_setting(account, "smtp_starttls", True)),
    }


async def ensure_icloud_credentials(*, store: Any, account: Mapping[str, Any]) -> Dict[str, Any]:
    account_id = str(account.get("account_id") or "").strip()
    tokens = await store.get_tokens_async(account_id)
    return _imap_credentials(store, account, tokens)


class _OneLineCommands:
    """The last look, whatever built the command: imaplib sends its arguments as they are."""

    def _command(self, name: str, *args: Any) -> bytes:
        for arg in args:
            _one_line(arg.decode("latin-1") if isinstance(arg, (bytes, bytearray)) else arg, "mail command")
        return super()._command(name, *args)  # type: ignore[misc]


class _ImapConnection(_OneLineCommands, imaplib.IMAP4_SSL):
    pass


def _connect_imap(creds: Mapping[str, Any]) -> imaplib.IMAP4_SSL:
    conn = _ImapConnection(
        str(creds.get("imap_host") or ICLOUD_IMAP_HOST),
        int(creds.get("imap_port") or ICLOUD_IMAP_PORT),
        ssl_context=ssl.create_default_context(),
        timeout=IMAP_TIMEOUT_SECONDS,
    )
    conn.login(str(creds.get("username") or ""), str(creds.get("password") or ""))
    return conn


def _fetch_bytes(data: Iterable[Any]) -> bytes:
    chunks: list[bytes] = []
    for item in data or []:
        if isinstance(item, tuple):
            for child in item:
                if isinstance(child, bytes):
                    chunks.append(child)
        elif isinstance(item, bytes) and item not in {b")"}:
            chunks.append(item)
    return b"\r\n".join(chunks)


def _fetch_payload_bytes(data: Iterable[Any]) -> bytes:
    """The message literal from a FETCH response. Servers may add untagged
    lines (a FLAGS update after a writable SELECT marks the message \\Seen);
    those are bare bytes, not literals, and must never be glued in front of
    the headers, or the parser sees a message without a To: line."""
    literals: list[bytes] = []
    bare: list[bytes] = []
    for item in data or []:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
            literals.append(item[1])
        elif isinstance(item, bytes) and item not in {b")"}:
            bare.append(item)
    return b"\r\n".join(literals) if literals else b"\r\n".join(bare)


def _parse_internal_date_ms(raw: bytes) -> str:
    text = raw.decode("utf-8", errors="ignore")
    match = re.search(r'INTERNALDATE "([^"]+)"', text)
    if not match:
        return ""
    try:
        parsed = email.utils.parsedate_to_datetime(match.group(1))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return str(int(parsed.timestamp() * 1000))
    except Exception:
        return ""


def _said_by(part: Message) -> str:
    data = part.get_payload(decode=True) or b""
    try:
        return data.decode(part.get_content_charset() or "utf-8", errors="replace")
    except LookupError:   # a letter may name an alphabet nobody knows
        return data.decode("utf-8", errors="replace")


def _html_as_text(page: str) -> str:
    try:
        return email_html_to_text(page)
    except Exception as exc:   # a letter is written by anybody: it stays readable, with its tags
        _LOG.warning("[icloud] a letter is given with its tags: %s", type(exc).__name__)
        return re.sub(r"\s+", " ", page[:HTML_MOST]).strip()


def _plain_text_from_message(msg: Message) -> str:
    """Its text, else the text of its HTML, line by line; also of a letter that is nothing but HTML."""
    parts = [part for part in msg.walk() if not part.is_multipart() and part.get_content_disposition() != "attachment"]
    for part in parts:
        if str(part.get_content_type()).lower() == "text/plain":
            return _said_by(part)
    for part in parts:
        if str(part.get_content_type()).lower() == "text/html":
            return _html_as_text(_said_by(part))
    return "" if msg.is_multipart() else _said_by(msg)


def _attachment_metadata(msg: Message) -> list[Dict[str, Any]]:
    out: list[Dict[str, Any]] = []
    for index, part in enumerate(msg.walk()):
        if part.is_multipart():
            continue
        filename = _decode_header_value(part.get_filename() or "")
        disposition = str(part.get_content_disposition() or "").lower()
        if not filename and disposition != "attachment":
            continue
        payload = part.get_payload(decode=True) or b""
        out.append(
            {
                "part_id": str(index),
                "attachment_id": f"part:{index}",
                "filename": filename or f"attachment-{index}",
                "mime_type": str(part.get_content_type() or "application/octet-stream"),
                "size_bytes": len(payload),
            }
        )
    return out


def _summary_from_headers(
    *,
    mailbox: str,
    uid: str,
    header_bytes: bytes,
    fetch_meta: bytes,
    size_bytes: int = 0,
    has_attachments: bool | None = None,
) -> Dict[str, Any]:
    msg = BytesParser(policy=email_policy.default).parsebytes(header_bytes)
    row = {
        "message_id": _message_id(mailbox=mailbox, uid=uid),
        "provider_message_id": str(msg.get("Message-ID") or "").strip(),
        "thread_id": "",
        "from": _decode_header_value(msg.get("From") or ""),
        "to": _decode_header_value(msg.get("To") or ""),
        "cc": _decode_header_value(msg.get("Cc") or ""),
        "subject": _decode_header_value(msg.get("Subject") or ""),
        "date": _decode_header_value(msg.get("Date") or ""),
        "internal_date": _parse_internal_date_ms(fetch_meta),
        "snippet": "",
        "body_excerpt": "",
        "body_truncated": False,
        "label_ids": [mailbox],
        "size_estimate": int(size_bytes or 0),
        "attachments": [],
        "has_attachments": has_attachments,
    }
    if not row["internal_date"]:
        try:
            parsed = email.utils.parsedate_to_datetime(row["date"])
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            row["internal_date"] = str(int(parsed.timestamp() * 1000))
        except Exception:
            pass
    return row


def _message_summary(*, mailbox: str, uid: str, raw: bytes, body_limit: int) -> Dict[str, Any]:
    msg = BytesParser(policy=email_policy.default).parsebytes(raw)
    body = _plain_text_from_message(msg)
    attachments = _attachment_metadata(msg)
    limit = max(0, int(body_limit or 0))
    return {
        "message_id": _message_id(mailbox=mailbox, uid=uid),
        "provider_message_id": str(msg.get("Message-ID") or "").strip(),
        "thread_id": "",
        "from": _decode_header_value(msg.get("From") or ""),
        "to": _decode_header_value(msg.get("To") or ""),
        "cc": _decode_header_value(msg.get("Cc") or ""),
        "subject": _decode_header_value(msg.get("Subject") or ""),
        "date": _decode_header_value(msg.get("Date") or ""),
        "internal_date": "",
        "snippet": body[:280].replace("\n", " ").strip(),
        "body_excerpt": body[: min(limit or 4000, 4000)],
        "body_truncated": bool(limit and len(body) > limit),
        "body": body[:limit] if limit else body,
        "label_ids": [mailbox],
        "size_estimate": len(raw),
        "attachments": attachments,
        "has_attachments": bool(attachments),
    }


def _uid_search(conn: Any, criteria: list[str]) -> tuple[str, list[Any]]:
    """SEARCH, also with letters outside English: IMAP takes those only as a counted literal with the charset named, and
    imaplib sends one literal, at the end."""
    wide = [index for index, value in enumerate(criteria) if not value.isascii()]
    if not wide:
        return conn.uid("SEARCH", None, *criteria)
    if len(wide) > 1:
        raise MailRequestInvalid("Letters outside English can stand in one part of a mail search only.")
    at = wide[0]
    conn.literal = _unquote(criteria[at]).encode("utf-8")
    try:
        typ, data = conn.uid("SEARCH", "CHARSET", "UTF-8", *criteria[: at - 1], *criteria[at + 1 :], criteria[at - 1])
    except imaplib.IMAP4.abort:
        raise
    except imaplib.IMAP4.error:
        typ, data = "NO", []
    if typ != "OK":
        raise MailRequestInvalid("This mail server can be searched with English letters only.")
    return typ, data


def _provider_error(exc: Exception, *, operation: str, account: Mapping[str, Any]) -> Dict[str, Any]:
    if isinstance(exc, MailRequestInvalid):
        return {
            "ok": False,
            "error": {
                "code": "mail_request_invalid",
                "message": str(exc),
                "category": "invalid_request",
                "user_action_required": False,
                "operation": operation,
            },
            "account": account,
        }
    return {
        "ok": False,
        "error": {
            "code": "icloud_provider_request_failed",
            "message": str(exc),
            "category": "provider_error",
            "user_action_required": False,
            "provider": "icloud",
            "operation": operation,
        },
        "account": account,
    }


def _search_sync(
    *,
    creds: Mapping[str, Any],
    account: Mapping[str, Any],
    mailbox: str,
    unread_only: bool,
    limit: int,
    query: str,
    from_email: str,
    to_email: str,
    subject: str,
    since: str,
    before: str,
    text: str,
) -> Dict[str, Any]:
    # Read before the server is asked: a request that can't be sent opens no mailbox.
    mailbox_norm = str(mailbox or "INBOX").strip() or "INBOX"
    mailbox_arg = imap_mailbox_arg(mailbox_norm)
    require_attachment = False

    def extract_attachment_filter(match: re.Match[str]) -> str:
        nonlocal require_attachment
        if match[0].startswith('"'):
            return match[0]
        require_attachment = True
        return " "

    criteria = _imap_search_criteria(
        query=_ATTACHMENT_QUERY.sub(extract_attachment_filter, query),
        unread_only=unread_only,
        from_email=from_email,
        to_email=to_email,
        subject=subject,
        since=since,
        before=before,
        text=text,
    )
    conn = _connect_imap(creds)
    try:
        typ, _ = conn.select(mailbox_arg, readonly=True)
        if typ != "OK":
            raise RuntimeError(f"Could not select iCloud mailbox {mailbox_norm!r}.")
        typ, data = _uid_search(conn, criteria)
        if typ != "OK":
            raise RuntimeError("iCloud IMAP search failed.")
        uids = [item.decode("ascii") for item in (data[0].split() if data and data[0] else [])]
        result_limit = max(1, min(int(limit or 20), 50))
        examination_limit = _ATTACHMENT_CANDIDATE_LIMIT if require_attachment else result_limit
        selected_uids = list(reversed(uids))[:examination_limit]
        examined = unknown = 0
        rows: list[Dict[str, Any]] = []
        for uid in selected_uids:
            examined += 1
            typ, fetched = conn.uid(
                "FETCH",
                uid,
                "(INTERNALDATE RFC822.SIZE BODYSTRUCTURE BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM TO CC SUBJECT DATE)])",
            )
            if typ != "OK":
                unknown += 1
                continue
            header_bytes, meta, has_attachments = fetch_header_and_structure(fetched)
            if has_attachments is None:
                unknown += 1
            if require_attachment and has_attachments is not True:
                continue
            size_match = re.search(rb"RFC822\.SIZE\s+(\d+)", meta)
            size_bytes = int(size_match.group(1)) if size_match else 0
            rows.append(_summary_from_headers(
                mailbox=mailbox_norm, uid=uid, header_bytes=header_bytes, fetch_meta=meta,
                size_bytes=size_bytes, has_attachments=has_attachments,
            ))
            if len(rows) == result_limit:
                break
        result: Dict[str, Any] = {
            "ok": True,
            "messages": rows[:result_limit],
            "result_size_estimate": len(uids),
        }
        if require_attachment:
            candidates = len(uids)
            reached_limit = len(rows) == result_limit
            complete = unknown == 0 and (reached_limit or examined == candidates)
            scan = {"examined": examined, "candidates": candidates, "unknown": unknown,
                    "complete": complete, "result_limit_reached": reached_limit}
            if not complete:
                scan["notice"] = f"Checked the newest {examined} of {candidates} matching messages for attachments."
                if unknown:
                    scan["notice"] += f" Attachment availability was unknown for {unknown} of those messages."
            result["attachment_scan"] = scan
        elif any(row["has_attachments"] is None for row in rows):
            result["attachment_note"] = "has_attachments is null when the mailbox could not say whether a message has files."
        return result
    finally:
        try:
            conn.close()
        except Exception:
            pass
        try:
            conn.logout()
        except Exception:
            pass


async def fetch_icloud_messages(
    *,
    store: Any,
    account: Mapping[str, Any],
    mailbox: str = "",
    unread_only: bool = True,
    limit: int = 20,
    query: str = "",
    gmail_query: str = "",
    from_email: str = "",
    to_email: str = "",
    subject: str = "",
    since: str = "",
    before: str = "",
    text: str = "",
    **_: Any,
) -> Dict[str, Any]:
    creds = await ensure_icloud_credentials(store=store, account=account)
    if not creds.get("ok"):
        return creds
    try:
        return await asyncio.to_thread(
            _search_sync,
            creds=creds,
            account=account,
            mailbox=mailbox or "INBOX",
            unread_only=unread_only,
            limit=limit,
            query=str(query or gmail_query or ""),
            from_email=from_email,
            to_email=to_email,
            subject=subject,
            since=since,
            before=before,
            text=text,
        )
    except Exception as exc:
        # Neither the address nor the server's own words: they can hold both, and what was searched for.
        log.warning("[email.icloud] search failed error=%s", type(exc).__name__)
        return _provider_error(exc, operation="imap_search", account=account)


def _fetch_message_sync(*, creds: Mapping[str, Any], mailbox: str, uid: str, body_limit: int) -> Dict[str, Any]:
    conn = _connect_imap(creds)
    try:
        typ, _ = conn.select(imap_mailbox_arg(mailbox), readonly=True)
        if typ != "OK":
            raise RuntimeError(f"Could not select iCloud mailbox {mailbox!r}.")
        typ, data = conn.uid("FETCH", uid, "(RFC822)")
        if typ != "OK":
            raise RuntimeError("iCloud IMAP message fetch failed.")
        raw = _fetch_payload_bytes(data)
        if not raw:
            raise RuntimeError("iCloud IMAP returned an empty message payload.")
        return {"ok": True, "message": _message_summary(mailbox=mailbox, uid=uid, raw=raw, body_limit=body_limit)}
    finally:
        try:
            conn.close()
        except Exception:
            pass
        try:
            conn.logout()
        except Exception:
            pass


def _fetch_head_sync(*, creds: Mapping[str, Any], mailbox: str, uid: str) -> Dict[str, Any]:
    conn = _connect_imap(creds)
    try:
        typ, _ = conn.select(imap_mailbox_arg(mailbox), readonly=True)
        if typ != "OK":
            raise RuntimeError(f"Could not select mailbox {mailbox!r}.")
        typ, data = conn.uid("FETCH", uid, f"(BODY.PEEK[HEADER.FIELDS ({' '.join(HEAD_FIELDS)})])")
        raw = _fetch_payload_bytes(data) if typ == "OK" else b""
        if not raw.strip():
            raise RuntimeError("The mailbox returned no header for this message.")
        return {"ok": True, "head": message_head(BytesParser(policy=email_policy.default).parsebytes(raw, headersonly=True))}
    finally:
        try:
            conn.close()
        except Exception:
            pass
        try:
            conn.logout()
        except Exception:
            pass


async def fetch_icloud_head(*, store: Any, account: Mapping[str, Any], message_id: str) -> Dict[str, Any]:
    """Who wrote one message, its subject and its date. Its text is never fetched."""
    wanted = str(message_id or "").strip()
    if not wanted:
        return {"ok": False, "error": {"code": "email_message_id_required", "message": "message_id is required."}}
    creds = await ensure_icloud_credentials(store=store, account=account)
    if not creds.get("ok"):
        return creds
    try:
        mailbox, uid = _parse_message_id(wanted, default_mailbox="INBOX")
        return await asyncio.to_thread(_fetch_head_sync, creds=creds, mailbox=mailbox, uid=uid)
    except Exception as exc:
        return _provider_error(exc, operation="imap_head_fetch", account=account)


async def fetch_icloud_message(
    *,
    store: Any,
    account: Mapping[str, Any],
    message_id: str,
    body_limit: int = 20000,
    mailbox: str = "",
    **_: Any,
) -> Dict[str, Any]:
    wanted = str(message_id or "").strip()
    if not wanted:
        return {"ok": False, "error": {"code": "email_message_id_required", "message": "message_id is required."}}
    creds = await ensure_icloud_credentials(store=store, account=account)
    if not creds.get("ok"):
        return creds
    try:
        mailbox_norm, uid = _parse_message_id(wanted, default_mailbox=mailbox or "INBOX")
        return await asyncio.to_thread(_fetch_message_sync, creds=creds, mailbox=mailbox_norm, uid=uid, body_limit=body_limit)
    except Exception as exc:
        return _provider_error(exc, operation="imap_message_fetch", account=account)


# What a caller may ask for at most: the size of a whole mail at most services.
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024


def _fetch_attachment_sync(*, creds: Mapping[str, Any], mailbox: str, uid: str, attachment_id: str, max_bytes: int) -> Dict[str, Any]:
    raw_message = None
    conn = _connect_imap(creds)
    try:
        conn.select(imap_mailbox_arg(mailbox), readonly=True)
        typ, data = conn.uid("FETCH", uid, "(RFC822)")
        if typ != "OK":
            raise RuntimeError("iCloud IMAP attachment fetch failed.")
        raw_message = _fetch_payload_bytes(data)
    finally:
        try:
            conn.close()
        except Exception:
            pass
        try:
            conn.logout()
        except Exception:
            pass
    msg = BytesParser(policy=email_policy.default).parsebytes(raw_message or b"")
    wanted_index = str(attachment_id or "").replace("part:", "", 1)
    for index, part in enumerate(msg.walk()):
        if str(index) != wanted_index or part.is_multipart():
            continue
        payload = part.get_payload(decode=True) or b""
        max_size = max(1, min(int(max_bytes or 0), MAX_ATTACHMENT_BYTES))
        if len(payload) > max_size:
            return {
                "ok": False,
                "error": {
                    "code": "email_attachment_too_large",
                    "message": f"This attachment has {len(payload)} bytes. At most {max_size} bytes can be read here.",
                    "size_bytes": len(payload),
                    "max_bytes": max_size,
                },
            }
        mime_type = str(part.get_content_type() or "application/octet-stream")
        text = ""
        if mime_type.startswith("text/") or mime_type in {"application/json", "application/xml"}:
            text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        return {
            "ok": True,
            "message_id": _message_id(mailbox=mailbox, uid=uid),
            "attachment": {
                "part_id": str(index),
                "attachment_id": f"part:{index}",
                "filename": _decode_header_value(part.get_filename() or "") or f"attachment-{index}",
                "mime_type": mime_type,
                "size_bytes": len(payload),
            },
            "size_bytes": len(payload),
            "mime_type": mime_type,
            "filename": _decode_header_value(part.get_filename() or "") or f"attachment-{index}",
            "base64": base64.b64encode(payload).decode("ascii"),
            "text": text,
        }
    return {"ok": False, "error": {"code": "email_attachment_not_found", "message": "Attachment was not found on this message."}}


async def fetch_icloud_attachment(
    *,
    store: Any,
    account: Mapping[str, Any],
    message_id: str,
    attachment_id: str,
    max_bytes: int = 5 * 1024 * 1024,
    mailbox: str = "",
    **_: Any,
) -> Dict[str, Any]:
    creds = await ensure_icloud_credentials(store=store, account=account)
    if not creds.get("ok"):
        return creds
    try:
        mailbox_norm, uid = _parse_message_id(message_id, default_mailbox=mailbox or "INBOX")
        return await asyncio.to_thread(
            _fetch_attachment_sync,
            creds=creds,
            mailbox=mailbox_norm,
            uid=uid,
            attachment_id=attachment_id,
            max_bytes=max_bytes,
        )
    except Exception as exc:
        return _provider_error(exc, operation="imap_attachment_fetch", account=account)


def _smtp_send_sync(*, creds: Mapping[str, Any], msg: EmailMessage) -> Dict[str, Any]:
    recipients = [
        address
        # only headers that are there: one empty value makes getaddresses answer nothing for all of them
        for _, address in email.utils.getaddresses(
            [str(value) for name in ("To", "Cc", "Bcc") for value in (msg.get_all(name) or []) if str(value).strip()]
        )
        if address
    ]
    if not recipients:
        raise RuntimeError("No SMTP recipients were provided.")
    if msg.get("Bcc"):
        del msg["Bcc"]
    with smtplib.SMTP(str(creds.get("smtp_host") or ICLOUD_SMTP_HOST), int(creds.get("smtp_port") or ICLOUD_SMTP_PORT), timeout=45) as smtp:
        if bool(creds.get("smtp_starttls", True)):
            smtp.starttls(context=ssl.create_default_context())
        smtp.login(str(creds.get("username") or ""), str(creds.get("password") or ""))
        refused = smtp.send_message(msg, from_addr=str(creds.get("username") or ""), to_addrs=recipients)
    return {"ok": True, "provider_message_id": str(msg.get("Message-ID") or ""), "refused": refused}


def _send_draft_sync(*, creds: Mapping[str, Any], mailbox: str, uid: str, sent_mailbox: str = "") -> Dict[str, Any]:
    """Transmit a stored draft byte-for-byte, then remove it from the mailbox.

    Sending is SMTP, storage is IMAP: a client's "send draft" is exactly this
    sequence. The bytes the person reviewed in Drafts are the bytes that go
    out; only Bcc is stripped from the transmitted copy, as mail clients do.
    The draft is expunged only after the SMTP server accepted the message."""
    conn = _connect_imap(creds)
    try:
        # read-only for the fetch: no flag changes, no untagged FLAGS lines in the response
        typ, _ = conn.select(imap_mailbox_arg(mailbox), readonly=True)
        if typ != "OK":
            raise RuntimeError(f"Could not select IMAP mailbox {mailbox!r}.")
        typ, data = conn.uid("FETCH", uid, "(RFC822)")
        if typ != "OK":
            raise RuntimeError("IMAP draft fetch failed.")
        raw = _fetch_payload_bytes(data)
        if not raw:
            return {"ok": False, "error": {"code": "email_draft_not_found", "message": "The draft was not found in the mailbox."}}
        msg = BytesParser(policy=email_policy.default).parsebytes(raw)
        header_values = [
            str(value)
            for name in ("To", "Cc", "Bcc")
            for value in (msg.get_all(name) or [])
            if str(value or "").strip()
        ]
        recipients = [address for _, address in email.utils.getaddresses(header_values) if address]
        if not recipients:
            log.warning(
                "[icloud.send_draft] no recipient parsed: uid=%s fetch_items=%s raw_len=%s header_names=%s",
                uid,
                [type(item).__name__ + (f"[{len(item)}]" if isinstance(item, tuple) else "") for item in (data or [])],
                len(raw), list(msg.keys())[:12],
            )
            return {"ok": False, "error": {"code": "recipient_required", "message": "The draft has no recipient."}}
        if msg.get("Bcc"):
            del msg["Bcc"]
        sender = str(creds.get("username") or "")
        with smtplib.SMTP(str(creds.get("smtp_host") or ICLOUD_SMTP_HOST), int(creds.get("smtp_port") or ICLOUD_SMTP_PORT), timeout=60) as smtp:
            if bool(creds.get("smtp_starttls", True)):
                smtp.starttls(context=ssl.create_default_context())
            smtp.login(sender, str(creds.get("password") or ""))
            refused = smtp.sendmail(sender, recipients, msg.as_bytes())
        # SMTP leaves no record: a mail client appends the transmitted copy to
        # Sent itself, so the sender's own mailbox shows what went out.
        sent_copy = ""
        if sent_mailbox:
            try:
                typ, _ = conn.append(imap_mailbox_arg(sent_mailbox), "\\Seen", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
                sent_copy = sent_mailbox if typ == "OK" else ""
            except Exception as exc:  # noqa: BLE001 - the send already happened; report, do not fail
                log.warning("[icloud.send_draft] sent copy not appended to %r: %s", sent_mailbox, type(exc).__name__)
        # The message has gone out. Whatever fails from here on is no failed send: told so, a caller would send it twice.
        removed = False
        try:
            typ, _ = conn.select(imap_mailbox_arg(mailbox), readonly=False)  # writable only for the removal
            if typ == "OK":
                marked, _ = conn.uid("STORE", uid, "+FLAGS", r"(\Deleted)")
                cleared, _ = conn.expunge()
                removed = marked == cleared == "OK"
        except Exception as exc:  # noqa: BLE001 - report, do not fail
            log.warning("[icloud.send_draft] sent, but the draft is still there: %s", type(exc).__name__)
        return {
            "ok": True,
            "sent_copy_mailbox": sent_copy,
            "provider_message_id": str(msg.get("Message-ID") or ""),
            "subject": _decode_header_value(msg.get("Subject") or ""),
            "recipients": recipients,
            "refused": refused,
            "attachment_count": len(_attachment_metadata(msg)),
            "draft_removed": removed,
        }
    finally:
        try:
            conn.close()
        except Exception:
            pass
        try:
            conn.logout()
        except Exception:
            pass


async def send_icloud_draft(*, store: Any, account: Mapping[str, Any], draft_id: str, mailbox: str = "Drafts", sent_mailbox: str = "", **_: Any) -> Dict[str, Any]:
    creds = await ensure_icloud_credentials(store=store, account=account)
    if not creds.get("ok"):
        return creds
    try:
        mailbox_norm, uid = _parse_message_id(draft_id, default_mailbox=mailbox or "Drafts")
        return await asyncio.to_thread(_send_draft_sync, creds=creds, mailbox=mailbox_norm, uid=uid, sent_mailbox=sent_mailbox)
    except Exception as exc:
        return _provider_error(exc, operation="smtp_send_draft", account=account)


def _append_sent_copy_sync(*, creds: Mapping[str, Any], mailbox: str, raw: bytes) -> Dict[str, Any]:
    conn = _connect_imap(creds)
    try:
        typ, _ = conn.append(imap_mailbox_arg(mailbox), "\\Seen", imaplib.Time2Internaldate(time.time()), raw)
        return {"ok": typ == "OK", "mailbox": mailbox if typ == "OK" else ""}
    finally:
        try:
            conn.logout()
        except Exception:
            pass


async def append_icloud_sent_copy(*, store: Any, account: Mapping[str, Any], msg: EmailMessage, mailbox: str) -> Dict[str, Any]:
    """After an SMTP send, file the transmitted copy in the Sent mailbox the
    way a mail client does; SMTP alone leaves no record on the sender's side."""
    creds = await ensure_icloud_credentials(store=store, account=account)
    if not creds.get("ok") or not mailbox:
        return {"ok": False, "mailbox": ""}
    try:
        return await asyncio.to_thread(_append_sent_copy_sync, creds=creds, mailbox=mailbox, raw=msg.as_bytes())
    except Exception as exc:  # noqa: BLE001 - the send already happened; report, do not fail
        log.warning("[icloud.send] sent copy not appended to %r: %s", mailbox, type(exc).__name__)
        return {"ok": False, "mailbox": ""}


async def send_icloud_message(*, store: Any, account: Mapping[str, Any], msg: EmailMessage) -> Dict[str, Any]:
    creds = await ensure_icloud_credentials(store=store, account=account)
    if not creds.get("ok"):
        return creds
    try:
        return await asyncio.to_thread(_smtp_send_sync, creds=creds, msg=msg)
    except Exception as exc:
        return _provider_error(exc, operation="smtp_send", account=account)
