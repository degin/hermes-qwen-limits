"""Лимиты подписки Qwen Plus для статус-бара. Вер. 4.

GET /api/plugins/qwen-limits/usage[?refresh=1] ->
    {level, windows: [{id, used_percent, resets_at_ms}], low, status,
     resets_available, reset_expires_at_ms, token_source, updated_at, error?, stale_token?}

Источник данных — приватные эндпоинты веб-приложения chat.qwen.ai
(официального API квоты у подписки нет, см. docs/design/qwen-subscription.md в QwenLM/qwen-code):
  GET  https://sg-entitlement.qwen.com/api/entitlement/agent/usage
        data: {status, remainingPercent, resetAt (мс), memberType, lowCredits{...}}
  GET  https://sg-entitlement.qwen.com/api/entitlement/reset_card/remain
        data: {coupons: [{status: UNUSED, gmtExpire (мс), ...}]}

Авторизация — access JWT веб-сессии chat.qwen.ai. Единственный источник:
  %APPDATA%/Qwen/Local Storage/leveldb — WAL-логи приложения Qwen, где значения
  лежат открытым текстом. Читается только самое свежее живое access-JWT,
  строго read-only; токен уходит только на хосты *.qwen.com.
  Сессию плагин не обновляет: refresh-cookie и auth.qwen.ai не трогаются.
  Браузерные профили (Chrome и др.) не читаются.
Токены наружу (в окно) не отдаются: уходят только проценты и времена сброса.
Живого access-JWT нет (приложение давно не запускалось, вход не выполнен) — ошибка no_token.
"""

import base64
import glob
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from fastapi import APIRouter

router = APIRouter()

ENTITLEMENT = "https://sg-entitlement.qwen.com"
PARAMS = "?biz_id=ai_qwen&chat_client=h5&fr=pc&pr=qwen-i18n"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
# Версия фронтенда chat.qwen.ai: сервер требует заголовки source и Version.
FE_VERSION = "0.3.54"
CACHE_TTL = 60
JWT_RE = re.compile(rb"eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")

# На машине могут стоять прокси-переменные (VPN/туннель) — они уводят запросы
# sg-*.qwen.com на WAF-челлендж. Ходим напрямую, независимо от окружения.
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

LOCK = threading.Lock()
CACHE = {"ts": 0.0, "data": None}


def _ls_dir():
    ro = os.environ.get("APPDATA", str(Path.home()))
    return os.path.join(ro, "Qwen", "Local Storage", "leveldb")


def _payload(tok: str):
    try:
        p = tok.split(".")[1]
        p += "=" * (-len(p) % 4)
        return json.loads(base64.urlsafe_b64decode(p))
    except Exception:
        return None


def _jwt_exp(tok: str):
    """exp access-токена из payload; None для refresh-токенов и мусора."""
    d = _payload(tok)
    if not d or d.get("type") == "refresh_token":
        return None
    exp = d.get("exp")
    return exp if isinstance(exp, (int, float)) else None


def _best_token():
    """Самый свежий живой access JWT из leveldb приложения Qwen: (token, source, exp)."""
    now = time.time()
    best = (0.0, None, None)
    horizon = now + 90 * 24 * 3600
    lsdir = _ls_dir()
    if os.path.isdir(lsdir):
        try:
            logs = sorted(glob.glob(os.path.join(lsdir, "*.log")), key=os.path.getmtime, reverse=True)[:3]
            for f in logs:
                blob = Path(f).read_bytes()
                for m in JWT_RE.finditer(blob):
                    tok = m.group().decode()
                    exp = _jwt_exp(tok)
                    if exp and now < exp < horizon and exp > best[0]:
                        best = (float(exp), tok, "qwen-app")
        except OSError:
            pass
    return best[1], best[2], best[0]


def _call(url: str, token: str, method: str = "GET") -> dict:
    req = urllib.request.Request(url, method=method)
    req.add_header("User-Agent", UA)
    req.add_header("Accept", "application/json")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Referer", "https://chat.qwen.ai/")
    req.add_header("Origin", "https://chat.qwen.ai")
    if method == "POST":
        req.add_header("Content-Type", "application/json")
        req.data = b"{}"
    with OPENER.open(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8")
    if raw.lstrip().startswith("<"):
        raise RuntimeError("waf_challenge")
    return json.loads(raw)


def _data(payload: dict) -> dict:
    """Эндпоинты отдают {success, data, httpCode,...}; при success=false — в ошибку."""
    if isinstance(payload, dict) and payload.get("success"):
        return payload.get("data") or {}
    code = payload.get("errorCode") if isinstance(payload, dict) else None
    raise RuntimeError(str(code or "bad_payload"))


def _usage_call(token: str):
    """Запрос квоты: (data, error_code). error_code None при успехе."""
    try:
        return _data(_call(ENTITLEMENT + "/api/entitlement/agent/usage" + PARAMS, token)), None
    except urllib.error.HTTPError as exc:
        return None, f"http_{exc.code}"
    except RuntimeError as exc:
        code = str(exc)
        return None, "not_logged_in" if code == "NOT_LOGIN" else (code[:60] or "bad_payload")
    except Exception as exc:  # noqa: BLE001 - сеть/разбор: чип покажет причину
        return None, str(exc)[:60] or "network"


def _fetch() -> dict:
    token, source, exp = _best_token()
    if not token:
        return {"error": "no_token", "windows": []}

    result = {"windows": [], "token_source": source}
    usage, err = _usage_call(token)
    if err:
        return {"error": err, "windows": [], "token_source": source}

    remaining = usage.get("remainingPercent")
    if type(remaining) in (int, float) and 0 <= remaining <= 100:
        reset = usage.get("resetAt")
        result["windows"].append({
            "id": "week",
            "used_percent": max(0.0, min(100.0, 100.0 - float(remaining))),
            "resets_at_ms": int(reset) if isinstance(reset, (int, float)) else None,
        })
    if isinstance(usage.get("lowCredits"), dict):
        result["low"] = usage["lowCredits"]
    result["status"] = usage.get("status")
    result["level"] = usage.get("memberType")

    try:
        cards = _data(_call(ENTITLEMENT + "/api/entitlement/reset_card/remain" + PARAMS, token))
        unused = [c for c in (cards.get("coupons") or []) if isinstance(c, dict) and c.get("status") == "UNUSED"]
        result["resets_available"] = len(unused)
        exps = [c.get("gmtExpire") for c in unused if isinstance(c.get("gmtExpire"), (int, float))]
        result["reset_expires_at_ms"] = min(exps) if exps else None
    except Exception:  # noqa: BLE001 - второстепенное
        result["resets_available"] = None

    if not result["windows"]:
        result["error"] = "no_usage_fields"
    if exp and exp - time.time() < 5 * 60:
        result["stale_token"] = True
    result["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z"
    return result


def _get_data(force: bool) -> dict:
    with LOCK:
        fresh = CACHE["data"] is not None and (time.time() - CACHE["ts"]) < CACHE_TTL
        if force or not fresh:
            CACHE["data"] = _fetch()
            CACHE["ts"] = time.time()
        return CACHE["data"]


@router.get("/usage")
def usage(refresh: int = 0) -> dict:
    return _get_data(bool(refresh))
