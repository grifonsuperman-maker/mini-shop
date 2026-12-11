"""Minimal Telegram Bot API client; never log the URL (it contains the token)."""

from http.client import HTTPException
import json
import re
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


class TelegramUnavailable(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def bot_id(token):
    match = re.fullmatch(r"([1-9][0-9]{3,19}):[A-Za-z0-9_-]{25,100}", token)
    return match[1] if match else ""


def request_bot(token, method, payload=None):
    if not bot_id(token) or method not in {"getMe", "getUpdates", "sendMessage"}:
        raise TelegramUnavailable
    request = Request(
        f"https://api.telegram.org/bot{token}/{method}",
        json.dumps(payload or {}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with build_opener(NoRedirect).open(request, timeout=3) as response:
            data = json.loads(response.read(768_001))
    except HTTPError as error:
        error.close()
        raise TelegramUnavailable from None
    except (OSError, ValueError, HTTPException):
        raise TelegramUnavailable from None
    if not isinstance(data, dict) or data.get("ok") is not True:
        raise TelegramUnavailable
    return data.get("result")


def matching_chat(updates, expected_text, earliest):
    if not isinstance(updates, list):
        return None
    for update in reversed(updates):
        if not isinstance(update, dict):
            continue
        message = update.get("message")
        if not isinstance(message, dict):
            continue
        chat = message.get("chat")
        sender = message.get("from")
        if not isinstance(chat, dict) or not isinstance(sender, dict):
            continue
        chat_id = chat.get("id")
        date = message.get("date")
        if (
            message.get("text") == expected_text
            and type(date) is int and date >= earliest
            and chat.get("type") == "private"
            and type(chat_id) is int and 0 < chat_id < 2**52
            and sender.get("id") == chat_id and sender.get("is_bot") is False
        ):
            return chat_id
    return None
