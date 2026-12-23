"""Yandex Mail MCP Server — расширенный набор инструментов.

Асинхронный сервер на базе aiosmtplib + aioimaplib. Все обращения к серверу
идут через UID, а не sequence number, чтобы операции не ломались между
сессиями (sequence number смещаются при удалениях).
"""

from __future__ import annotations

import asyncio
import base64
import email
import mimetypes
import os
import re
import ssl
from contextlib import asynccontextmanager
from datetime import datetime
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, make_msgid, parseaddr
from pathlib import Path
from typing import Any, AsyncIterator

import aioimaplib
import aiosmtplib
import certifi
from dotenv import load_dotenv
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

load_dotenv()

YANDEX_EMAIL = os.getenv("YANDEX_EMAIL", "")
YANDEX_APP_PASSWORD = os.getenv("YANDEX_APP_PASSWORD", "")

SMTP_HOST = "smtp.yandex.ru"
SMTP_PORT = 465
IMAP_HOST = "imap.yandex.ru"
IMAP_PORT = 993

server: Server = Server("yandex-mail-mcp")


# ---------------------------------------------------------------------------
# SSL / окружение
# ---------------------------------------------------------------------------


def _ssl_context() -> ssl.SSLContext:
    """SSL-контекст с CA-бандлом из certifi.

    На python.org-сборках macOS системный keychain недоступен, без явного
    cafile хендшейк падает на SSLCertVerificationError.
    """
    return ssl.create_default_context(cafile=certifi.where())


def _require_creds() -> None:
    if not YANDEX_EMAIL or not YANDEX_APP_PASSWORD:
        raise RuntimeError("Не заданы YANDEX_EMAIL или YANDEX_APP_PASSWORD в .env")


# ---------------------------------------------------------------------------
# IMAP UTF-7 (modified UTF-7, RFC 3501) — для имён папок с кириллицей
# ---------------------------------------------------------------------------


def _imap_utf7_encode(s: str) -> str:
    """Кодирует имя папки в IMAP UTF-7."""
    out: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        if not buf:
            return
        b = "".join(buf).encode("utf-16-be")
        enc = base64.b64encode(b).rstrip(b"=").replace(b"/", b",").decode("ascii")
        out.append(f"&{enc}-")
        buf.clear()

    for ch in s:
        if 0x20 <= ord(ch) <= 0x7E:
            flush()
            if ch == "&":
                out.append("&-")
            else:
                out.append(ch)
        else:
            buf.append(ch)
    flush()
    return "".join(out)


def _imap_utf7_decode(s: str | bytes) -> str:
    """Декодирует имя папки из IMAP UTF-7."""
    if isinstance(s, bytes):
        s = s.decode("ascii", errors="replace")
    out: list[str] = []
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "&":
            end = s.find("-", i + 1)
            if end == -1:
                out.append(s[i:])
                break
            inner = s[i + 1 : end]
            if not inner:
                out.append("&")
            else:
                padded = inner.replace(",", "/") + "=" * (-len(inner) % 4)
                try:
                    out.append(base64.b64decode(padded).decode("utf-16-be"))
                except Exception:
                    out.append(s[i : end + 1])
            i = end + 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


# ---------------------------------------------------------------------------
# Парсинг писем
# ---------------------------------------------------------------------------


def _decode_mime_header(raw: str | None) -> str:
    if not raw:
        return ""
    try:
        return str(make_header(decode_header(raw)))
    except Exception:
        return raw


def _extract_text_from_part(part: email.message.Message) -> str:
    payload = part.get_payload(decode=True)
    if payload is None or isinstance(payload, list):
        return ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except (LookupError, UnicodeDecodeError):
        return payload.decode("utf-8", errors="replace")


def _extract_body(msg: email.message.Message) -> str:
    if msg.is_multipart():
        plain_parts: list[str] = []
        html_parts: list[str] = []
        for part in msg.walk():
            if part.is_multipart():
                continue
            disposition = (part.get("Content-Disposition") or "").lower()
            if "attachment" in disposition:
                continue
            ctype = part.get_content_type()
            text = _extract_text_from_part(part)
            if not text:
                continue
            if ctype == "text/plain":
                plain_parts.append(text)
            elif ctype == "text/html":
                html_parts.append(text)
        if plain_parts:
            return "\n".join(plain_parts).strip()
        if html_parts:
            stripped = re.sub(r"<[^>]+>", "", "\n".join(html_parts))
            return re.sub(r"\n\s*\n", "\n\n", stripped).strip()
        return ""
    return _extract_text_from_part(msg).strip()


def _list_attachments(msg: email.message.Message) -> list[dict[str, Any]]:
    attachments: list[dict[str, Any]] = []
    if not msg.is_multipart():
        return attachments
    for part in msg.walk():
        if part.is_multipart():
            continue
        disposition = (part.get("Content-Disposition") or "").lower()
        filename = part.get_filename()
        if "attachment" in disposition or filename:
            payload = part.get_payload(decode=True)
            attachments.append(
                {
                    "filename": _decode_mime_header(filename) or "(без имени)",
                    "content_type": part.get_content_type(),
                    "size": len(payload) if payload else 0,
                }
            )
    return attachments


def _parse_fetch_response(lines: list[Any]) -> bytes | None:
    """Достаёт сырые байты письма из fetch-ответа aioimaplib.

    Ответ обычно: [b'<seq> FETCH (BODY[] {N}', b'<raw bytes>', b')', b'OK ...']
    Берём элемент сразу после строки с literal-маркером `{N}`.
    """
    for idx, line in enumerate(lines):
        if isinstance(line, (bytes, bytearray)) and re.search(rb"\{(\d+)\}", line):
            if idx + 1 < len(lines):
                nxt = lines[idx + 1]
                if isinstance(nxt, (bytes, bytearray)):
                    return bytes(nxt)
    # fallback: самая длинная байтовая строка
    candidates = [
        bytes(l) for l in lines if isinstance(l, (bytes, bytearray)) and len(l) > 200
    ]
    return max(candidates, key=len) if candidates else None


# ---------------------------------------------------------------------------
# IMAP session helper
# ---------------------------------------------------------------------------


async def _imap_connect() -> aioimaplib.IMAP4_SSL:
    """Подключение и вход, до трёх попыток.

    Если связь оборвалась сразу после приветствия, aioimaplib зависает так,
    что его не прерывает даже asyncio.wait_for. Поэтому ждём через
    asyncio.wait и бросаем зависшую попытку. Неверный пароль не повторяем.
    """

    async def hello_and_login(client: aioimaplib.IMAP4_SSL) -> Any:
        await client.wait_hello_from_server()
        return await client.login(YANDEX_EMAIL, YANDEX_APP_PASSWORD)

    for _ in range(3):
        client = aioimaplib.IMAP4_SSL(
            host=IMAP_HOST,
            port=IMAP_PORT,
            ssl_context=_ssl_context(),
            timeout=30,
        )
        attempt = asyncio.ensure_future(hello_and_login(client))
        done, _ = await asyncio.wait({attempt}, timeout=10)
        if not done:
            attempt.cancel()
            if client.protocol.transport:
                client.protocol.transport.abort()
            continue
        try:
            resp = attempt.result()
        except (asyncio.TimeoutError, OSError, aioimaplib.AioImapException):
            continue
        if resp.result != "OK":
            detail = b" ".join(
                bytes(l) for l in resp.lines if isinstance(l, (bytes, bytearray))
            ).decode("utf-8", errors="replace")
            raise RuntimeError(f"IMAP login failed: {resp.result} {detail}")
        return client
    raise RuntimeError(
        f"Яндекс Почта ({IMAP_HOST}) не отвечает, три попытки. "
        "Проверьте интернет и VPN."
    )


@asynccontextmanager
async def _imap_session(
    mailbox: str | None = "INBOX",
    *,
    readonly: bool = False,
) -> AsyncIterator[aioimaplib.IMAP4_SSL]:
    _require_creds()
    client = await _imap_connect()
    try:
        if mailbox:
            encoded = _imap_utf7_encode(mailbox)
            # examine в aioimaplib 2.0.1 не всегда переводит state в SELECTED,
            # поэтому всегда используем select; readonly-флаг сохранён в API
            # как информационный (на случай будущих оптимизаций).
            sel_resp = await client.select(f'"{encoded}"')
            if sel_resp.result != "OK":
                raise RuntimeError(
                    f"Не удалось открыть папку {mailbox!r}: {sel_resp.result}"
                )
        yield client
    except asyncio.TimeoutError as exc:
        raise RuntimeError(
            "Яндекс Почта не ответила вовремя, операция могла не завершиться. "
            "Проверьте результат, прежде чем повторять."
        ) from exc
    finally:
        try:
            await asyncio.wait_for(client.logout(), 3)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Папки
# ---------------------------------------------------------------------------


SPECIAL_USE_RU = {
    "\\Sent": "Отправленные",
    "\\Trash": "Удалённые",
    "\\Junk": "Спам",
    "\\Drafts": "Черновики",
    "\\Archive": "Архив",
    "\\All": "Все письма",
    "\\Important": "Важные",
}


def _parse_list_line(line: bytes) -> dict[str, Any] | None:
    """Парсит ответ LIST: `(\\HasNoChildren \\Sent) "|" "&BB4-..."`."""
    text = line.decode("utf-8", errors="replace") if isinstance(line, bytes) else line
    m = re.match(r'^\((?P<flags>[^)]*)\)\s+"(?P<delim>[^"]*)"\s+(?P<name>.+)$', text)
    if not m:
        return None
    flags_str = m.group("flags").strip()
    flags = re.findall(r"\\\w+", flags_str)
    name_raw = m.group("name").strip()
    if name_raw.startswith('"') and name_raw.endswith('"'):
        name_raw = name_raw[1:-1]
    name = _imap_utf7_decode(name_raw)
    return {
        "name": name,
        "raw_name": name_raw,
        "delimiter": m.group("delim"),
        "flags": flags,
        "selectable": "\\Noselect" not in flags,
    }


async def _find_folder_by_flag(
    client: aioimaplib.IMAP4_SSL, flag: str
) -> str | None:
    resp = await client.list('""', "*")
    if resp.result != "OK":
        return None
    for line in resp.lines:
        if not isinstance(line, (bytes, bytearray)):
            continue
        parsed = _parse_list_line(bytes(line))
        if parsed and flag in parsed["flags"]:
            return parsed["name"]
    return None


# ---------------------------------------------------------------------------
# Search criteria builder
# ---------------------------------------------------------------------------


def _to_imap_date(s: str) -> str:
    """ISO `YYYY-MM-DD` → IMAP `DD-Mon-YYYY`."""
    dt = datetime.strptime(s, "%Y-%m-%d")
    return dt.strftime("%d-%b-%Y")


def _build_search_criteria(
    *,
    from_addr: str | None = None,
    to_addr: str | None = None,
    subject: str | None = None,
    body: str | None = None,
    since: str | None = None,
    before: str | None = None,
    unseen_only: bool = False,
    seen_only: bool = False,
) -> list[str]:
    parts: list[str] = []
    if unseen_only:
        parts.append("UNSEEN")
    if seen_only:
        parts.append("SEEN")
    if from_addr:
        parts.extend(["FROM", f'"{from_addr}"'])
    if to_addr:
        parts.extend(["TO", f'"{to_addr}"'])
    if subject:
        parts.extend(["SUBJECT", f'"{subject}"'])
    if body:
        parts.extend(["BODY", f'"{body}"'])
    if since:
        parts.extend(["SINCE", _to_imap_date(since)])
    if before:
        parts.extend(["BEFORE", _to_imap_date(before)])
    if not parts:
        parts.append("ALL")
    return parts


def _has_non_ascii(*values: str | None) -> bool:
    return any(v and not v.isascii() for v in values)


# ---------------------------------------------------------------------------
# IMAP операции
# ---------------------------------------------------------------------------


async def _fetch_email_by_uid(
    client: aioimaplib.IMAP4_SSL, uid: str, *, peek: bool = True
) -> dict[str, Any] | None:
    part = "BODY.PEEK[]" if peek else "BODY[]"
    resp = await client.uid("fetch", uid, f"({part})")
    if resp.result != "OK":
        return None
    raw = _parse_fetch_response(resp.lines)
    if raw is None:
        return None
    msg = email.message_from_bytes(raw)
    seen = False
    # читать флаги отдельным запросом не обязательно, можно из FLAGS-секции
    return {
        "uid": uid,
        "from": _decode_mime_header(msg.get("From")),
        "to": _decode_mime_header(msg.get("To")),
        "cc": _decode_mime_header(msg.get("Cc")),
        "subject": _decode_mime_header(msg.get("Subject")),
        "date": msg.get("Date", ""),
        "message_id": msg.get("Message-ID", ""),
        "in_reply_to": msg.get("In-Reply-To", ""),
        "references": msg.get("References", ""),
        "body": _extract_body(msg),
        "attachments": _list_attachments(msg),
        "_seen": seen,
        "_raw_msg": msg,
    }


async def _uid_search(
    client: aioimaplib.IMAP4_SSL, criteria: list[str], non_ascii: bool
) -> list[str]:
    if non_ascii:
        resp = await client.uid_search(*criteria, charset="UTF-8")
    else:
        resp = await client.uid_search(*criteria)
    if resp.result != "OK":
        raise RuntimeError(f"UID SEARCH failed: {resp.result}")
    raw = resp.lines[0] if resp.lines else b""
    if isinstance(raw, bytes):
        raw = raw.decode("ascii", errors="ignore")
    return raw.split()


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------


async def send_email(
    to_email: str,
    subject: str,
    body: str,
    *,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    reply_to: str | None = None,
    attachments: list[str] | None = None,
    html_body: str | None = None,
    inline_images: list[dict[str, str]] | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
) -> str:
    _require_creds()
    msg = EmailMessage()
    msg["From"] = YANDEX_EMAIL
    msg["To"] = to_email
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=YANDEX_EMAIL.split("@")[-1] or "yandex.ru")
    if cc:
        msg["Cc"] = ", ".join(cc)
    if reply_to:
        msg["Reply-To"] = reply_to
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references

    msg.set_content(body, subtype="plain", charset="utf-8")
    if html_body:
        msg.add_alternative(html_body, subtype="html", charset="utf-8")
        if inline_images:
            html_part = msg.get_payload()[-1]
            for img in inline_images:
                img_path = Path(img["path"]).expanduser()
                if not img_path.is_file():
                    raise FileNotFoundError(f"Файл inline-картинки не найден: {img_path}")
                ctype, _ = mimetypes.guess_type(img_path.name)
                if not ctype or not ctype.startswith("image/"):
                    ctype = "image/jpeg"
                maintype, subtype = ctype.split("/", 1)
                cid = img["cid"]
                html_part.add_related(
                    img_path.read_bytes(),
                    maintype=maintype,
                    subtype=subtype,
                    cid=f"<{cid}>",
                    filename=img_path.name,
                )

    if attachments:
        for path_str in attachments:
            p = Path(path_str).expanduser()
            if not p.is_file():
                raise FileNotFoundError(f"Файл вложения не найден: {p}")
            ctype, encoding = mimetypes.guess_type(p.name)
            if ctype is None or encoding is not None:
                ctype = "application/octet-stream"
            maintype, subtype = ctype.split("/", 1)
            data = p.read_bytes()
            msg.add_attachment(
                data,
                maintype=maintype,
                subtype=subtype,
                filename=p.name,
            )

    recipients = [to_email] + (cc or []) + (bcc or [])
    await aiosmtplib.send(
        msg,
        hostname=SMTP_HOST,
        port=SMTP_PORT,
        username=YANDEX_EMAIL,
        password=YANDEX_APP_PASSWORD,
        use_tls=True,
        tls_context=_ssl_context(),
        recipients=recipients,
        timeout=30,
    )
    extras = []
    if cc:
        extras.append(f"cc={cc}")
    if bcc:
        extras.append(f"bcc={bcc}")
    if attachments:
        extras.append(f"attachments={[Path(a).name for a in attachments]}")
    extras_s = f" ({', '.join(extras)})" if extras else ""
    return f"Письмо отправлено на {to_email}{extras_s}"


async def get_unread_emails(limit: int = 5) -> list[dict[str, Any]]:
    return await search_emails(limit=limit, unseen_only=True)


async def search_emails(
    *,
    folder: str = "INBOX",
    from_addr: str | None = None,
    to_addr: str | None = None,
    subject: str | None = None,
    body: str | None = None,
    since: str | None = None,
    before: str | None = None,
    unseen_only: bool = False,
    seen_only: bool = False,
    limit: int = 20,
) -> list[dict[str, Any]]:
    criteria = _build_search_criteria(
        from_addr=from_addr,
        to_addr=to_addr,
        subject=subject,
        body=body,
        since=since,
        before=before,
        unseen_only=unseen_only,
        seen_only=seen_only,
    )
    non_ascii = _has_non_ascii(from_addr, to_addr, subject, body)
    results: list[dict[str, Any]] = []
    async with _imap_session(mailbox=folder, readonly=True) as client:
        uids = await _uid_search(client, criteria, non_ascii)
        target = uids[-limit:][::-1]
        for uid in target:
            msg_data = await _fetch_email_by_uid(client, uid)
            if msg_data is None:
                continue
            msg_data.pop("_raw_msg", None)
            msg_data.pop("_seen", None)
            results.append(msg_data)
    return results


async def list_emails(
    folder: str = "INBOX", limit: int = 20, offset: int = 0
) -> list[dict[str, Any]]:
    async with _imap_session(mailbox=folder, readonly=True) as client:
        uids = await _uid_search(client, ["ALL"], non_ascii=False)
        # самые новые в конце; берём срез с конца с учётом offset
        end = len(uids) - offset
        start = max(0, end - limit)
        target = uids[start:end][::-1]
        results: list[dict[str, Any]] = []
        for uid in target:
            msg_data = await _fetch_email_by_uid(client, uid)
            if msg_data is None:
                continue
            msg_data.pop("_raw_msg", None)
            msg_data.pop("_seen", None)
            results.append(msg_data)
    return results


async def get_email(uid: str, folder: str = "INBOX") -> dict[str, Any]:
    async with _imap_session(mailbox=folder, readonly=True) as client:
        data = await _fetch_email_by_uid(client, uid)
        if data is None:
            raise RuntimeError(f"Письмо UID={uid} не найдено в папке {folder!r}")
        data.pop("_raw_msg", None)
        data.pop("_seen", None)
        return data


async def list_folders() -> list[dict[str, Any]]:
    async with _imap_session(mailbox=None) as client:
        resp = await client.list('""', "*")
        if resp.result != "OK":
            raise RuntimeError(f"LIST failed: {resp.result}")
        out: list[dict[str, Any]] = []
        for line in resp.lines:
            if not isinstance(line, (bytes, bytearray)):
                continue
            parsed = _parse_list_line(bytes(line))
            if parsed:
                out.append(parsed)
        return out


async def mark_as_read(uid: str, folder: str = "INBOX") -> str:
    async with _imap_session(mailbox=folder) as client:
        resp = await client.uid("store", uid, "+FLAGS", "(\\Seen)")
        if resp.result != "OK":
            raise RuntimeError(f"STORE failed: {resp.result}")
    return f"Письмо UID={uid} в {folder!r} помечено прочитанным"


async def mark_as_unread(uid: str, folder: str = "INBOX") -> str:
    async with _imap_session(mailbox=folder) as client:
        resp = await client.uid("store", uid, "-FLAGS", "(\\Seen)")
        if resp.result != "OK":
            raise RuntimeError(f"STORE failed: {resp.result}")
    return f"Письмо UID={uid} в {folder!r} помечено непрочитанным"


async def move_email(uid: str, to_folder: str, from_folder: str = "INBOX") -> str:
    encoded = _imap_utf7_encode(to_folder)
    async with _imap_session(mailbox=from_folder) as client:
        resp = await client.uid("move", uid, f'"{encoded}"')
        if resp.result != "OK":
            # fallback: COPY + STORE \Deleted + EXPUNGE
            cp = await client.uid("copy", uid, f'"{encoded}"')
            if cp.result != "OK":
                raise RuntimeError(f"MOVE/COPY failed: {resp.result}/{cp.result}")
            await client.uid("store", uid, "+FLAGS", "(\\Deleted)")
            await client.expunge()
    return f"Письмо UID={uid} перемещено: {from_folder!r} → {to_folder!r}"


async def delete_email(uid: str, folder: str = "INBOX") -> str:
    """Перемещает письмо в Корзину (без перманентного удаления)."""
    async with _imap_session(mailbox=None) as client:
        trash = await _find_folder_by_flag(client, "\\Trash")
    if not trash:
        trash = "Удалённые"
    return await move_email(uid, to_folder=trash, from_folder=folder)


async def reply_to_email(
    uid: str,
    body: str,
    *,
    folder: str = "INBOX",
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    attachments: list[str] | None = None,
    html_body: str | None = None,
    inline_images: list[dict[str, str]] | None = None,
    reply_all: bool = False,
) -> str:
    async with _imap_session(mailbox=folder, readonly=True) as client:
        original = await _fetch_email_by_uid(client, uid)
    if not original:
        raise RuntimeError(f"Оригинал UID={uid} не найден")

    raw_msg: email.message.Message = original["_raw_msg"]
    orig_from = raw_msg.get("From", "")
    orig_subject = original["subject"] or ""

    _, sender_email = parseaddr(orig_from)
    if not sender_email:
        raise RuntimeError(f"Не удалось разобрать адрес отправителя: {orig_from!r}")

    subject = (
        orig_subject
        if orig_subject.lower().startswith("re:")
        else f"Re: {orig_subject}"
    )

    quoted = "\n".join(f"> {line}" for line in (original["body"] or "").splitlines())
    full_body = (
        f"{body}\n\n"
        f"On {original['date']}, {orig_from} wrote:\n{quoted}"
    )

    msg_id = raw_msg.get("Message-ID", "").strip()
    refs_old = raw_msg.get("References", "").strip()
    refs_new = (refs_old + " " + msg_id).strip() if msg_id else refs_old

    cc_list = list(cc or [])
    if reply_all:
        for header in ("To", "Cc"):
            for _, addr in getaddresses(raw_msg.get_all(header, [])):
                if addr and addr.lower() != YANDEX_EMAIL.lower() and addr != sender_email:
                    if addr not in cc_list:
                        cc_list.append(addr)

    return await send_email(
        to_email=sender_email,
        subject=subject,
        body=full_body,
        cc=cc_list or None,
        bcc=bcc,
        attachments=attachments,
        html_body=html_body,
        inline_images=inline_images,
        in_reply_to=msg_id or None,
        references=refs_new or None,
    )


# ---------------------------------------------------------------------------
# Tool registration
# ---------------------------------------------------------------------------


@server.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name="send_email",
            description=(
                "Отправляет письмо через Яндекс.Почту (SMTP, SSL). "
                "Поддерживает кириллицу, cc/bcc/reply_to, вложения и HTML-версию "
                "с inline-картинками (для подписи с логотипом)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "to_email": {"type": "string", "description": "Email получателя"},
                    "subject": {"type": "string", "description": "Тема письма"},
                    "body": {"type": "string", "description": "Текст письма (plain, UTF-8). Обязателен — используется как fallback для клиентов без HTML."},
                    "cc": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Копия (Cc)",
                    },
                    "bcc": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Скрытая копия (Bcc)",
                    },
                    "reply_to": {
                        "type": "string",
                        "description": "Reply-To адрес",
                    },
                    "attachments": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Список абсолютных путей к локальным файлам",
                    },
                    "html_body": {
                        "type": "string",
                        "description": "HTML-версия письма. Если задан, письмо отправится как multipart/alternative (text + html). На картинки ссылайся через cid:<id>.",
                    },
                    "inline_images": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string", "description": "Абсолютный путь к файлу"},
                                "cid": {"type": "string", "description": "Content-ID без угловых скобок"},
                            },
                            "required": ["path", "cid"],
                        },
                        "description": "Картинки, встраиваемые в HTML-тело по cid (подпись с лого и т.п.). Используется только вместе с html_body.",
                    },
                },
                "required": ["to_email", "subject", "body"],
            },
        ),
        Tool(
            name="get_unread_emails",
            description="Последние N непрочитанных писем из INBOX (не помечает прочитанными).",
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "default": 5,
                        "minimum": 1,
                        "maximum": 50,
                    }
                },
            },
        ),
        Tool(
            name="search_emails",
            description=(
                "Поиск писем по любой комбинации критериев "
                "(from/to/subject/body/since/before/непрочитанные)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "folder": {"type": "string", "default": "INBOX"},
                    "from_addr": {"type": "string"},
                    "to_addr": {"type": "string"},
                    "subject": {"type": "string"},
                    "body": {"type": "string"},
                    "since": {
                        "type": "string",
                        "description": "Дата от (включительно), формат YYYY-MM-DD",
                    },
                    "before": {
                        "type": "string",
                        "description": "Дата до (исключительно), формат YYYY-MM-DD",
                    },
                    "unseen_only": {"type": "boolean", "default": False},
                    "seen_only": {"type": "boolean", "default": False},
                    "limit": {
                        "type": "integer",
                        "default": 20,
                        "minimum": 1,
                        "maximum": 100,
                    },
                },
            },
        ),
        Tool(
            name="list_emails",
            description="Листинг писем в любой папке с пагинацией (новые сверху).",
            inputSchema={
                "type": "object",
                "properties": {
                    "folder": {"type": "string", "default": "INBOX"},
                    "limit": {
                        "type": "integer",
                        "default": 20,
                        "minimum": 1,
                        "maximum": 100,
                    },
                    "offset": {"type": "integer", "default": 0, "minimum": 0},
                },
            },
        ),
        Tool(
            name="get_email",
            description="Полное содержимое письма по UID (включая список вложений).",
            inputSchema={
                "type": "object",
                "properties": {
                    "uid": {"type": "string"},
                    "folder": {"type": "string", "default": "INBOX"},
                },
                "required": ["uid"],
            },
        ),
        Tool(
            name="list_folders",
            description=(
                "Список всех папок с человекочитаемыми именами и SPECIAL-USE флагами "
                "(Sent, Trash, Drafts, Junk и т.п.)."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="mark_as_read",
            description="Помечает письмо прочитанным.",
            inputSchema={
                "type": "object",
                "properties": {
                    "uid": {"type": "string"},
                    "folder": {"type": "string", "default": "INBOX"},
                },
                "required": ["uid"],
            },
        ),
        Tool(
            name="mark_as_unread",
            description="Снимает флаг \\Seen с письма.",
            inputSchema={
                "type": "object",
                "properties": {
                    "uid": {"type": "string"},
                    "folder": {"type": "string", "default": "INBOX"},
                },
                "required": ["uid"],
            },
        ),
        Tool(
            name="move_email",
            description="Перемещает письмо между папками (использует IMAP MOVE с fallback на COPY+EXPUNGE).",
            inputSchema={
                "type": "object",
                "properties": {
                    "uid": {"type": "string"},
                    "to_folder": {"type": "string"},
                    "from_folder": {"type": "string", "default": "INBOX"},
                },
                "required": ["uid", "to_folder"],
            },
        ),
        Tool(
            name="delete_email",
            description="Перемещает письмо в Корзину (находит её по SPECIAL-USE \\Trash).",
            inputSchema={
                "type": "object",
                "properties": {
                    "uid": {"type": "string"},
                    "folder": {"type": "string", "default": "INBOX"},
                },
                "required": ["uid"],
            },
        ),
        Tool(
            name="reply_to_email",
            description=(
                "Отвечает на письмо: цитирует оригинал, сохраняет In-Reply-To/References "
                "и тему 'Re: ...'. Поддерживает HTML и inline-картинки (как send_email)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "uid": {"type": "string"},
                    "body": {"type": "string"},
                    "folder": {"type": "string", "default": "INBOX"},
                    "cc": {"type": "array", "items": {"type": "string"}},
                    "bcc": {"type": "array", "items": {"type": "string"}},
                    "attachments": {"type": "array", "items": {"type": "string"}},
                    "html_body": {"type": "string", "description": "HTML-версия ответа"},
                    "inline_images": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string"},
                                "cid": {"type": "string"},
                            },
                            "required": ["path", "cid"],
                        },
                    },
                    "reply_all": {"type": "boolean", "default": False},
                },
                "required": ["uid", "body"],
            },
        ),
    ]


# ---------------------------------------------------------------------------
# Tool dispatch
# ---------------------------------------------------------------------------


def _format_email_card(m: dict[str, Any], idx: int | None = None) -> str:
    head = f"--- Письмо {idx} ---\n" if idx is not None else "--- Письмо ---\n"
    parts = [
        head,
        f"UID: {m.get('uid', '')}\n",
        f"От: {m.get('from', '')}\n",
        f"Кому: {m.get('to', '')}\n",
    ]
    if m.get("cc"):
        parts.append(f"Cc: {m['cc']}\n")
    parts.append(f"Дата: {m.get('date', '')}\n")
    parts.append(f"Тема: {m.get('subject', '')}\n")
    if m.get("attachments"):
        names = [a["filename"] for a in m["attachments"]]
        parts.append(f"Вложения: {', '.join(names)}\n")
    parts.append(f"\n{m.get('body', '')}\n")
    return "".join(parts)


def _format_emails(emails: list[dict[str, Any]]) -> str:
    if not emails:
        return "Писем не найдено."
    chunks = [f"Найдено писем: {len(emails)}\n"]
    for i, m in enumerate(emails, 1):
        chunks.append(_format_email_card(m, i))
    return "\n".join(chunks)


def _format_folders(folders: list[dict[str, Any]]) -> str:
    if not folders:
        return "Папок не найдено."
    chunks = [f"Папок: {len(folders)}\n"]
    for f in folders:
        flags = " ".join(f["flags"]) if f["flags"] else "—"
        special = next(
            (SPECIAL_USE_RU[fl] for fl in f["flags"] if fl in SPECIAL_USE_RU),
            "",
        )
        suffix = f"  [{special}]" if special else ""
        chunks.append(f"• {f['name']}{suffix}  (flags: {flags})")
    return "\n".join(chunks)


@server.call_tool()
async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
    if name == "send_email":
        result = await send_email(
            to_email=arguments["to_email"],
            subject=arguments["subject"],
            body=arguments["body"],
            cc=arguments.get("cc"),
            bcc=arguments.get("bcc"),
            reply_to=arguments.get("reply_to"),
            attachments=arguments.get("attachments"),
            html_body=arguments.get("html_body"),
            inline_images=arguments.get("inline_images"),
        )
        return [TextContent(type="text", text=result)]

    if name == "get_unread_emails":
        emails = await get_unread_emails(limit=int(arguments.get("limit", 5)))
        return [TextContent(type="text", text=_format_emails(emails))]

    if name == "search_emails":
        emails = await search_emails(
            folder=arguments.get("folder", "INBOX"),
            from_addr=arguments.get("from_addr"),
            to_addr=arguments.get("to_addr"),
            subject=arguments.get("subject"),
            body=arguments.get("body"),
            since=arguments.get("since"),
            before=arguments.get("before"),
            unseen_only=bool(arguments.get("unseen_only", False)),
            seen_only=bool(arguments.get("seen_only", False)),
            limit=int(arguments.get("limit", 20)),
        )
        return [TextContent(type="text", text=_format_emails(emails))]

    if name == "list_emails":
        emails = await list_emails(
            folder=arguments.get("folder", "INBOX"),
            limit=int(arguments.get("limit", 20)),
            offset=int(arguments.get("offset", 0)),
        )
        return [TextContent(type="text", text=_format_emails(emails))]

    if name == "get_email":
        m = await get_email(
            uid=arguments["uid"], folder=arguments.get("folder", "INBOX")
        )
        return [TextContent(type="text", text=_format_email_card(m))]

    if name == "list_folders":
        folders = await list_folders()
        return [TextContent(type="text", text=_format_folders(folders))]

    if name == "mark_as_read":
        text = await mark_as_read(
            uid=arguments["uid"], folder=arguments.get("folder", "INBOX")
        )
        return [TextContent(type="text", text=text)]

    if name == "mark_as_unread":
        text = await mark_as_unread(
            uid=arguments["uid"], folder=arguments.get("folder", "INBOX")
        )
        return [TextContent(type="text", text=text)]

    if name == "move_email":
        text = await move_email(
            uid=arguments["uid"],
            to_folder=arguments["to_folder"],
            from_folder=arguments.get("from_folder", "INBOX"),
        )
        return [TextContent(type="text", text=text)]

    if name == "delete_email":
        text = await delete_email(
            uid=arguments["uid"], folder=arguments.get("folder", "INBOX")
        )
        return [TextContent(type="text", text=text)]

    if name == "reply_to_email":
        text = await reply_to_email(
            uid=arguments["uid"],
            body=arguments["body"],
            folder=arguments.get("folder", "INBOX"),
            cc=arguments.get("cc"),
            bcc=arguments.get("bcc"),
            attachments=arguments.get("attachments"),
            html_body=arguments.get("html_body"),
            inline_images=arguments.get("inline_images"),
            reply_all=bool(arguments.get("reply_all", False)),
        )
        return [TextContent(type="text", text=text)]

    raise ValueError(f"Неизвестный инструмент: {name}")


async def main() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )


if __name__ == "__main__":
    asyncio.run(main())
