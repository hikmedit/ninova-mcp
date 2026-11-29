"""Read-only access to the user's İTÜ mailbox (İTÜMail) over IMAP.

İTÜMail accepts the same İTÜ username and password as Ninova/OBS on
``imap.itu.edu.tr:993`` (implicit TLS). Everything here opens folders with
``EXAMINE`` (read-only) and fetches bodies with ``BODY.PEEK`` so reading a
message never marks it as seen, moves, or deletes anything.
"""

from __future__ import annotations

import email
import imaplib
import os
import re
import socket
from dataclasses import dataclass
from datetime import date, datetime
from email.header import decode_header, make_header
from email.message import Message
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path
from typing import Any, Iterable

from .env import load_ninova_env
from .parsing import clean_text, make_soup, sanitize_filename

DEFAULT_IMAP_HOST = "imap.itu.edu.tr"
DEFAULT_IMAP_PORT = 993
DEFAULT_TIMEOUT = 60
MAX_LIST_LIMIT = 200

_LIST_RE = re.compile(rb'\((?P<flags>[^)]*)\)\s+(?P<delim>"[^"]*"|NIL)\s+(?P<name>.+)$')
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class ItuMailError(RuntimeError):
    """Base İTÜMail error."""


class ItuMailAuthError(ItuMailError):
    """Login rejected or credentials missing."""


@dataclass(slots=True)
class ItuMailCredentials:
    username: str
    password: str

    @classmethod
    def from_env(cls) -> "ItuMailCredentials":
        load_ninova_env()
        username = os.getenv("ITU_USERNAME") or os.getenv("NINOVA_USERNAME")
        password = os.getenv("ITU_PASSWORD") or os.getenv("NINOVA_PASSWORD")
        if not username or not password:
            raise ItuMailAuthError(
                "ITU_USERNAME/ITU_PASSWORD or NINOVA_USERNAME/NINOVA_PASSWORD must both be set."
            )
        # İTÜMail logs in with the bare username, like girisv3.
        username = username.strip()
        if username.lower().endswith("@itu.edu.tr"):
            username = username[: -len("@itu.edu.tr")]
        return cls(username=username, password=password)


# --------------------------------------------------------------------- helpers


def decode_mime_words(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value))).strip()
    except Exception:
        return value.strip()


def _format_addresses(value: str | None) -> list[dict[str, str]]:
    if not value:
        return []
    result = []
    for name, address in getaddresses([value]):
        name = decode_mime_words(name)
        if not name and not address:
            continue
        result.append({"name": name, "address": address})
    return result


def _iso_date(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return parsedate_to_datetime(value).isoformat()
    except Exception:
        return value


def imap_date(value: str | date) -> str:
    """Return an IMAP SEARCH date (``20-Nov-2026``) from ISO text or a date."""
    if isinstance(value, str):
        text = value.strip()
        try:
            parsed = datetime.fromisoformat(text).date()
        except ValueError as exc:
            raise ItuMailError(f"Dates must be ISO formatted (YYYY-MM-DD), got {value!r}.") from exc
    elif isinstance(value, datetime):
        parsed = value.date()
    else:
        parsed = value
    return f"{parsed.day:02d}-{_MONTHS[parsed.month - 1]}-{parsed.year}"


def decode_imap_utf7(name: str) -> str:
    """Decode IMAP's modified UTF-7 folder names (RFC 3501 5.1.3)."""
    out: list[str] = []
    i = 0
    while i < len(name):
        ch = name[i]
        if ch != "&":
            out.append(ch)
            i += 1
            continue
        end = name.find("-", i)
        if end == -1:
            out.append(name[i:])
            break
        chunk = name[i + 1 : end]
        if not chunk:
            out.append("&")
        else:
            b64 = chunk.replace(",", "/")
            b64 += "=" * (-len(b64) % 4)
            import base64

            out.append(base64.b64decode(b64).decode("utf-16-be", errors="replace"))
        i = end + 1
    return "".join(out)


def encode_imap_utf7(name: str) -> str:
    if all(0x20 <= ord(ch) <= 0x7E for ch in name):
        return name.replace("&", "&-")
    import base64

    out: list[str] = []
    buffer: list[str] = []

    def flush() -> None:
        if buffer:
            raw = "".join(buffer).encode("utf-16-be")
            out.append("&" + base64.b64encode(raw).decode().rstrip("=").replace("/", ",") + "-")
            buffer.clear()

    for ch in name:
        if 0x20 <= ord(ch) <= 0x7E:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            buffer.append(ch)
    flush()
    return "".join(out)


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def parse_list_line(line: bytes) -> dict[str, Any] | None:
    match = _LIST_RE.match(line.strip())
    if not match:
        return None
    raw_name = match.group("name").decode("ascii", errors="replace").strip()
    if raw_name.startswith('"') and raw_name.endswith('"'):
        raw_name = raw_name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    flags = match.group("flags").decode("ascii", errors="replace").split()
    return {"name": decode_imap_utf7(raw_name), "raw_name": raw_name, "flags": flags}


def html_to_text(html: str) -> str:
    soup = make_soup(html)
    for tag in soup(["script", "style", "head"]):
        tag.decompose()
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for block in soup.find_all(["p", "div", "tr", "li", "h1", "h2", "h3", "h4", "table"]):
        block.append("\n")
    text = soup.get_text()
    lines = [clean_text(line) for line in text.splitlines()]
    collapsed: list[str] = []
    for line in lines:
        if line or (collapsed and collapsed[-1]):
            collapsed.append(line)
    return "\n".join(collapsed).strip()


def _part_text(part: Message) -> str:
    payload = part.get_payload(decode=True) or b""
    charset = part.get_content_charset() or "utf-8"
    for candidate in (charset, "utf-8", "iso-8859-9", "latin-1"):
        try:
            return payload.decode(candidate)
        except (LookupError, UnicodeDecodeError):
            continue
    return payload.decode("utf-8", errors="replace")


def _is_attachment(part: Message) -> bool:
    if part.is_multipart():
        return False
    disposition = (part.get("Content-Disposition") or "").lower()
    if disposition.startswith("attachment"):
        return True
    if part.get_filename() and not part.get_content_type().startswith("text/"):
        return True
    return False


def iter_attachments(message: Message) -> Iterable[tuple[int, Message]]:
    index = 0
    for part in message.walk():
        if _is_attachment(part):
            yield index, part
            index += 1


def extract_body(message: Message) -> tuple[str, str]:
    """Return (text, source) where source is 'text/plain' or 'text/html'."""
    plain: list[str] = []
    html: list[str] = []
    for part in message.walk():
        if part.is_multipart() or _is_attachment(part):
            continue
        ctype = part.get_content_type()
        if ctype == "text/plain":
            plain.append(_part_text(part))
        elif ctype == "text/html":
            html.append(_part_text(part))
    if plain and any(p.strip() for p in plain):
        return "\n\n".join(p.strip() for p in plain).strip(), "text/plain"
    if html:
        return "\n\n".join(html_to_text(h) for h in html).strip(), "text/html"
    return "", "none"


def _bodystructure_has_attachment(meta: bytes) -> bool:
    lowered = meta.lower()
    return b'"attachment"' in lowered or b'("name"' in lowered or b'"filename"' in lowered


# ---------------------------------------------------------------------- client


class ItuMailClient:
    """Read-only IMAP client for İTÜMail.

    A fresh connection is opened per call: tool calls are infrequent and this
    avoids dealing with idle disconnects from the server.
    """

    def __init__(self, host: str | None = None, port: int | None = None) -> None:
        self.host = host or os.getenv("ITUMAIL_IMAP_HOST") or DEFAULT_IMAP_HOST
        self.port = int(port or os.getenv("ITUMAIL_IMAP_PORT") or DEFAULT_IMAP_PORT)
        self.credentials = ItuMailCredentials.from_env()

    # -- connection

    def _connect(self) -> imaplib.IMAP4_SSL:
        try:
            conn = imaplib.IMAP4_SSL(self.host, self.port, timeout=DEFAULT_TIMEOUT)
        except (OSError, socket.timeout) as exc:
            raise ItuMailError(f"Could not reach {self.host}:{self.port}: {exc}") from exc
        try:
            conn.login(self.credentials.username, self.credentials.password)
        except imaplib.IMAP4.error as exc:
            try:
                conn.shutdown()
            except Exception:
                pass
            raise ItuMailAuthError(
                "İTÜMail rejected the login. Check the İTÜ username and password."
            ) from exc
        return conn

    @staticmethod
    def _close(conn: imaplib.IMAP4_SSL) -> None:
        try:
            conn.logout()
        except Exception:
            pass

    def _examine(self, conn: imaplib.IMAP4_SSL, folder: str) -> int:
        typ, data = conn.select(_quote(encode_imap_utf7(folder)), readonly=True)
        if typ != "OK":
            raise ItuMailError(f"Folder not found: {folder!r}. Use itumail_list_folders.")
        try:
            return int(data[0])
        except (TypeError, ValueError, IndexError):
            return 0

    # -- public API

    def auth_status(self) -> dict[str, Any]:
        conn = self._connect()
        try:
            total = self._examine(conn, "INBOX")
            typ, data = conn.uid("SEARCH", "UNSEEN")
            unseen = len(data[0].split()) if typ == "OK" and data and data[0] else 0
        finally:
            self._close(conn)
        return {
            "authenticated": True,
            "host": self.host,
            "username": self.credentials.username,
            "inbox_messages": total,
            "inbox_unseen": unseen,
        }

    def list_folders(self) -> dict[str, Any]:
        conn = self._connect()
        try:
            typ, data = conn.list()
            folders = []
            for line in data or []:
                if not isinstance(line, bytes):
                    continue
                parsed = parse_list_line(line)
                if not parsed or "\\Noselect" in parsed["flags"]:
                    continue
                try:
                    typ, status = conn.status(_quote(parsed["raw_name"]), "(MESSAGES UNSEEN)")
                except imaplib.IMAP4.error:
                    status = None
                counts: dict[str, int] = {}
                if status and isinstance(status[0], bytes):
                    for key, value in re.findall(rb"(MESSAGES|UNSEEN) (\d+)", status[0]):
                        counts[key.decode().lower()] = int(value)
                special = next(
                    (f.strip("\\").lower() for f in parsed["flags"] if f in ("\\Sent", "\\Trash", "\\Drafts", "\\Junk")),
                    None,
                )
                folders.append(
                    {
                        "name": parsed["name"],
                        "special_use": special or ("inbox" if parsed["name"].upper() == "INBOX" else None),
                        "messages": counts.get("messages"),
                        "unseen": counts.get("unseen"),
                    }
                )
        finally:
            self._close(conn)
        folders.sort(key=lambda f: (f["name"].upper() != "INBOX", f["name"].lower()))
        return {"folders": folders}

    def _search_uids(
        self,
        conn: imaplib.IMAP4_SSL,
        *,
        unread_only: bool,
        since: str | None,
        before: str | None,
        from_contains: str | None,
        to_contains: str | None,
        subject_contains: str | None,
        text_contains: str | None,
        has_flagged: bool,
    ) -> list[int]:
        ascii_criteria: list[str] = []
        literal_criteria: list[tuple[str, str]] = []
        if unread_only:
            ascii_criteria.append("UNSEEN")
        if has_flagged:
            ascii_criteria.append("FLAGGED")
        if since:
            ascii_criteria += ["SINCE", imap_date(since)]
        if before:
            ascii_criteria += ["BEFORE", imap_date(before)]
        for key, value in (
            ("FROM", from_contains),
            ("TO", to_contains),
            ("SUBJECT", subject_contains),
            ("TEXT", text_contains),
        ):
            if not value:
                continue
            if value.isascii():
                ascii_criteria += [key, _quote(value)]
            else:
                literal_criteria.append((key, value))

        def run(extra: list[str], literal: str | None = None) -> set[int]:
            args = list(extra) or ["ALL"]
            if literal is not None:
                conn.literal = literal.encode("utf-8")
                typ, data = conn.uid("SEARCH", "CHARSET", "UTF-8", *args)
            else:
                typ, data = conn.uid("SEARCH", *args)
            if typ != "OK":
                raise ItuMailError(f"IMAP search failed: {data!r}")
            return {int(x) for x in (data[0] or b"").split()}

        if not literal_criteria:
            return sorted(run(ascii_criteria))
        # imaplib can only send one literal per command, so each non-ASCII
        # criterion is its own SEARCH and the UID sets are intersected.
        result: set[int] | None = None
        for index, (key, value) in enumerate(literal_criteria):
            base = ascii_criteria if index == 0 else []
            uids = run(base + [key], literal=value)
            result = uids if result is None else result & uids
            if not result:
                break
        return sorted(result or set())

    def _fetch_summaries(self, conn: imaplib.IMAP4_SSL, uids: list[int]) -> list[dict[str, Any]]:
        if not uids:
            return []
        typ, data = conn.uid(
            "FETCH",
            ",".join(str(u) for u in uids),
            "(UID FLAGS RFC822.SIZE BODYSTRUCTURE "
            "BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT DATE)])",
        )
        if typ != "OK":
            raise ItuMailError(f"IMAP fetch failed: {data!r}")
        by_uid: dict[int, dict[str, Any]] = {}
        for item in data or []:
            if not isinstance(item, tuple) or len(item) < 2:
                continue
            meta, header_bytes = item[0], item[1]
            uid_match = re.search(rb"UID (\d+)", meta)
            if not uid_match:
                continue
            uid = int(uid_match.group(1))
            flags_match = re.search(rb"FLAGS \(([^)]*)\)", meta)
            flags = flags_match.group(1).decode(errors="replace").split() if flags_match else []
            size_match = re.search(rb"RFC822\.SIZE (\d+)", meta)
            headers = email.message_from_bytes(header_bytes)
            by_uid[uid] = {
                "uid": uid,
                "date": _iso_date(headers.get("Date")),
                "from": _format_addresses(headers.get("From")),
                "to": _format_addresses(headers.get("To")),
                "subject": decode_mime_words(headers.get("Subject")),
                "seen": "\\Seen" in flags,
                "flagged": "\\Flagged" in flags,
                "answered": "\\Answered" in flags,
                "has_attachments": _bodystructure_has_attachment(meta),
                "size": int(size_match.group(1)) if size_match else None,
            }
        return [by_uid[u] for u in uids if u in by_uid]

    def list_messages(
        self,
        folder: str = "INBOX",
        limit: int = 20,
        offset: int = 0,
        unread_only: bool = False,
        since: str | None = None,
        before: str | None = None,
        from_contains: str | None = None,
        to_contains: str | None = None,
        subject_contains: str | None = None,
        text_contains: str | None = None,
        flagged_only: bool = False,
    ) -> dict[str, Any]:
        limit = max(1, min(int(limit), MAX_LIST_LIMIT))
        offset = max(0, int(offset))
        conn = self._connect()
        try:
            total_in_folder = self._examine(conn, folder)
            uids = self._search_uids(
                conn,
                unread_only=unread_only,
                since=since,
                before=before,
                from_contains=from_contains,
                to_contains=to_contains,
                subject_contains=subject_contains,
                text_contains=text_contains,
                has_flagged=flagged_only,
            )
            # UIDs grow with arrival order: newest first.
            newest_first = list(reversed(uids))
            page = newest_first[offset : offset + limit]
            messages = self._fetch_summaries(conn, page)
        finally:
            self._close(conn)
        return {
            "folder": folder,
            "folder_total": total_in_folder,
            "matched": len(uids),
            "offset": offset,
            "returned": len(messages),
            "has_more": offset + len(messages) < len(uids),
            "messages": messages,
        }

    def _fetch_raw(self, conn: imaplib.IMAP4_SSL, uid: int) -> tuple[Message, list[str]]:
        typ, data = conn.uid("FETCH", str(int(uid)), "(UID FLAGS BODY.PEEK[])")
        if typ != "OK":
            raise ItuMailError(f"IMAP fetch failed: {data!r}")
        for item in data or []:
            if isinstance(item, tuple) and len(item) >= 2:
                flags_match = re.search(rb"FLAGS \(([^)]*)\)", item[0])
                flags = flags_match.group(1).decode(errors="replace").split() if flags_match else []
                return email.message_from_bytes(item[1]), flags
        raise ItuMailError(f"No message with UID {uid} in this folder.")

    def read_message(self, uid: int, folder: str = "INBOX", max_chars: int = 20000) -> dict[str, Any]:
        conn = self._connect()
        try:
            self._examine(conn, folder)
            message, flags = self._fetch_raw(conn, uid)
        finally:
            self._close(conn)
        body, source = extract_body(message)
        max_chars = max(500, int(max_chars))
        truncated = len(body) > max_chars
        attachments = []
        for index, part in iter_attachments(message):
            payload = part.get_payload(decode=True) or b""
            attachments.append(
                {
                    "index": index,
                    "filename": decode_mime_words(part.get_filename()) or f"attachment-{index}",
                    "content_type": part.get_content_type(),
                    "size": len(payload),
                }
            )
        return {
            "uid": int(uid),
            "folder": folder,
            "date": _iso_date(message.get("Date")),
            "from": _format_addresses(message.get("From")),
            "to": _format_addresses(message.get("To")),
            "cc": _format_addresses(message.get("Cc")),
            "reply_to": _format_addresses(message.get("Reply-To")),
            "subject": decode_mime_words(message.get("Subject")),
            "seen": "\\Seen" in flags,
            "body_source": source,
            "body": body[:max_chars],
            "body_truncated": truncated,
            "body_length": len(body),
            "attachments": attachments,
        }

    def download_attachment(
        self,
        uid: int,
        index: int,
        folder: str = "INBOX",
        output_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        conn = self._connect()
        try:
            self._examine(conn, folder)
            message, _ = self._fetch_raw(conn, uid)
        finally:
            self._close(conn)
        for current, part in iter_attachments(message):
            if current != int(index):
                continue
            name = sanitize_filename(decode_mime_words(part.get_filename()) or f"attachment-{index}")
            target_dir = Path(output_dir).expanduser() if output_dir else Path.home() / ".ninova_state" / "mail-attachments"
            target_dir = target_dir.resolve()
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / name
            stem, suffix = target.stem, target.suffix
            counter = 1
            while target.exists():
                target = target_dir / f"{stem}-{counter}{suffix}"
                counter += 1
            payload = part.get_payload(decode=True) or b""
            target.write_bytes(payload)
            return {
                "uid": int(uid),
                "folder": folder,
                "index": int(index),
                "filename": name,
                "content_type": part.get_content_type(),
                "size": len(payload),
                "path": str(target),
            }
        raise ItuMailError(f"Message {uid} has no attachment with index {index}.")
