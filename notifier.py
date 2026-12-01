"""Notification providers for the TaoPiaoPiao watcher.

Every provider is optional. Configure one or more in config.json under
`notify.providers`. A failure in one provider never blocks the others.

No third-party packages are used.
"""

from __future__ import annotations

import html
import json
import logging
import smtplib
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Any

LOG = logging.getLogger(__name__)
USER_AGENT = "tpp-watcher/1.0 (+https://github.com/)"


@dataclass
class Notification:
    title: str
    lines: list[str] = field(default_factory=list)
    link: str = ""

    def markdown(self) -> str:
        body = "\n".join(f"- {line}" for line in self.lines)
        if self.link:
            body += f"\n\n[查看详情]({self.link})"
        return f"## {self.title}\n\n{body}".strip()

    def html(self) -> str:
        items = "".join(f"<li>{html.escape(line)}</li>" for line in self.lines)
        link = ""
        if self.link:
            link = (
                f'<p><a href="{html.escape(self.link, quote=True)}">'
                "查看详情</a></p>"
            )
        return f"<h3>{html.escape(self.title)}</h3><ul>{items}</ul>{link}"

    def plain(self) -> str:
        body = "\n".join(f"- {line}" for line in self.lines)
        if self.link:
            body += f"\n{self.link}"
        return f"{self.title}\n\n{body}".strip()


@dataclass
class NotifyResult:
    provider: str
    ok: bool
    detail: str = ""


def _post_json(url: str, payload: dict[str, Any], headers: dict[str, str] | None = None) -> tuple[int, str]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": USER_AGENT,
            **(headers or {}),
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=25) as response:
        return response.status, response.read().decode("utf-8", "replace")


def _post_form(url: str, payload: dict[str, Any]) -> tuple[int, str]:
    data = urllib.parse.urlencode(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=25) as response:
        return response.status, response.read().decode("utf-8", "replace")


def _post_raw(url: str, body: bytes, headers: dict[str, str]) -> tuple[int, str]:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=25) as response:
        return response.status, response.read().decode("utf-8", "replace")


def _json_or_text(status: int, text: str) -> dict[str, Any]:
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else {"_status": status}
    except json.JSONDecodeError:
        return {"_status": status, "_text": text[:500]}


def _send_pushplus(options: dict[str, Any], note: Notification) -> str:
    token = options.get("token", "")
    if not token:
        raise ValueError("pushplus.token is empty")
    payload = {
        "token": token,
        "title": note.title,
        "content": note.markdown(),
        "template": options.get("template", "markdown"),
        "channel": options.get("channel", "wechat"),
    }
    if options.get("topic"):
        payload["topic"] = options["topic"]
    status, text = _post_json(options.get("url", "https://www.pushplus.plus/send"), payload)
    body = _json_or_text(status, text)
    if body.get("code") != 200:
        raise RuntimeError(f"PushPlus rejected the message: {body.get('msg') or body}")
    return "ok"


def _send_wxpusher(options: dict[str, Any], note: Notification) -> str:
    app_token = options.get("app_token") or options.get("appToken") or ""
    if not app_token:
        raise ValueError("wxpusher.app_token is empty")
    uids = options.get("uids") or []
    topic_ids = options.get("topic_ids") or options.get("topicIds") or []
    if isinstance(uids, str):
        uids = [uids]
    if isinstance(topic_ids, str):
        topic_ids = [topic_ids]
    if not uids and not topic_ids:
        raise ValueError("wxpusher needs uids and/or topic_ids")
    payload: dict[str, Any] = {
        "appToken": app_token,
        "content": note.markdown(),
        "summary": note.title,
        "contentType": options.get("content_type", 3),
    }
    if uids:
        payload["uids"] = uids
    if topic_ids:
        payload["topicIds"] = topic_ids
    if note.link:
        payload["url"] = note.link
    status, text = _post_json(
        options.get("url", "https://wxpusher.zjiecode.com/api/send/message"), payload
    )
    body = _json_or_text(status, text)
    if body.get("code") != 1000:
        raise RuntimeError(f"WxPusher rejected the message: {body.get('msg') or body}")
    return "ok"


def _send_serverchan(options: dict[str, Any], note: Notification) -> str:
    sendkey = options.get("sendkey", "")
    if not sendkey:
        raise ValueError("serverchan.sendkey is empty")
    uid = options.get("uid", "")
    if uid:
        url = options.get("url", f"https://{uid}.push.ft07.com/send/{sendkey}.send")
    else:
        url = options.get("url", f"https://sctapi.ftqq.com/{sendkey}.send")
    status, text = _post_form(url, {"title": note.title, "desp": note.markdown()})
    body = _json_or_text(status, text)
    if body.get("code") != 0:
        raise RuntimeError(f"ServerChan rejected the message: {body.get('message') or body}")
    return "ok"


def _send_telegram(options: dict[str, Any], note: Notification) -> str:
    bot_token = options.get("bot_token", "")
    chat_id = options.get("chat_id", "")
    if not bot_token or not chat_id:
        raise ValueError("telegram.bot_token and chat_id are required")
    api_server = options.get("api_server", "https://api.telegram.org").rstrip("/")
    body_lines = "\n".join(f"• {html.escape(line)}" for line in note.lines)
    text = f"<b>{html.escape(note.title)}</b>\n\n{body_lines}"
    if note.link:
        text += f'\n\n<a href="{html.escape(note.link, quote=True)}">查看详情</a>'
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if options.get("thread_id"):
        payload["message_thread_id"] = options["thread_id"]
    status, text = _post_json(f"{api_server}/bot{bot_token}/sendMessage", payload)
    body = _json_or_text(status, text)
    if not body.get("ok"):
        raise RuntimeError(f"Telegram rejected the message: {body.get('description') or body}")
    return "ok"


def _send_ntfy(options: dict[str, Any], note: Notification) -> str:
    server = options.get("server", "https://ntfy.sh").rstrip("/")
    topic = options.get("topic", "")
    if not topic:
        raise ValueError("ntfy.topic is empty")
    payload: dict[str, Any] = {
        "topic": topic,
        "title": note.title,
        "message": note.markdown(),
        "markdown": True,
        "priority": options.get("priority", 3),
        "tags": options.get("tags", ["ticket"]),
    }
    if note.link:
        payload["click"] = note.link
    status, text = _post_json(server, payload)
    body = _json_or_text(status, text)
    if not body.get("id"):
        raise RuntimeError(f"ntfy rejected the message: {body}")
    return "ok"


def _send_bark(options: dict[str, Any], note: Notification) -> str:
    key = options.get("key", "")
    if not key:
        raise ValueError("bark.key is empty")
    server = options.get("server", "https://api.day.app").rstrip("/")
    # Bark's path form is simple and works with both the public and self-hosted servers.
    title = urllib.parse.quote(note.title, safe="")
    body = urllib.parse.quote(note.plain(), safe="")
    url = f"{server}/{key}/{title}/{body}"
    params = {"group": options.get("group", "TaoPiaoPiao")}
    if note.link:
        params["url"] = note.link
    url += "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(url, headers={"User-Agent": "tpp-watcher/1.0"})
    with urllib.request.urlopen(request, timeout=25) as response:
        text = response.read().decode("utf-8", "replace")
        status = response.status
    body_json = _json_or_text(status, text)
    if body_json.get("code") not in (200, None):
        raise RuntimeError(f"Bark rejected the message: {body_json}")
    return "ok"


def _send_email(options: dict[str, Any], note: Notification) -> str:
    host = options.get("smtp_host", "")
    port = int(options.get("smtp_port", 465))
    username = options.get("username", "")
    password = options.get("password", "")
    sender = options.get("from") or username
    recipients = options.get("to") or []
    if isinstance(recipients, str):
        recipients = [recipients]
    if not host or not sender or not recipients:
        raise ValueError("email.smtp_host, email.from and email.to are required")

    message = EmailMessage()
    message["Subject"] = options.get("subject_prefix", "") + note.title
    message["From"] = sender
    message["To"] = ", ".join(recipients)
    message.set_content(note.plain())
    message.add_alternative(
        f"<html><body>{note.html()}</body></html>", subtype="html"
    )

    use_ssl = options.get("smtp_ssl", port == 465)
    if use_ssl:
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(host, port, timeout=25, context=context) as smtp:
            if username:
                smtp.login(username, password)
            smtp.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=25) as smtp:
            if options.get("starttls", False):
                smtp.starttls(context=ssl.create_default_context())
            if username:
                smtp.login(username, password)
            smtp.send_message(message)
    return "ok"


def _send_webhook(options: dict[str, Any], note: Notification) -> str:
    url = options.get("url", "")
    if not url:
        raise ValueError("webhook.url is empty")
    payload = {
        "title": note.title,
        "content": note.markdown(),
        "html": note.html(),
        "plain": note.plain(),
        "link": note.link,
    }
    status, text = _post_json(url, payload, headers=options.get("headers"))
    if not 200 <= status < 300:
        raise RuntimeError(f"Webhook returned HTTP {status}: {text[:300]}")
    return f"HTTP {status}"


SENDERS = {
    "pushplus": _send_pushplus,
    "wxpusher": _send_wxpusher,
    "serverchan": _send_serverchan,
    "serverchan3": _send_serverchan,
    "telegram": _send_telegram,
    "ntfy": _send_ntfy,
    "bark": _send_bark,
    "email": _send_email,
    "webhook": _send_webhook,
}


def send_all(
    providers: list[dict[str, Any]],
    note: Notification,
    dry_run: bool = False,
) -> list[NotifyResult]:
    results: list[NotifyResult] = []
    for provider in providers:
        if provider.get("enabled", True) is False:
            continue
        kind = str(provider.get("type", "")).lower()
        sender = SENDERS.get(kind)
        if sender is None:
            results.append(NotifyResult(kind or "<missing>", False, "unknown provider type"))
            continue
        if dry_run:
            results.append(NotifyResult(kind, True, "dry-run"))
            continue
        try:
            detail = sender(provider, note)
            LOG.info("notification sent via %s: %s", kind, detail)
            results.append(NotifyResult(kind, True, detail))
        except Exception as exc:  # noqa: BLE001 - each provider is independent
            LOG.warning("notification via %s failed: %s", kind, exc)
            results.append(NotifyResult(kind, False, str(exc)))
    return results
