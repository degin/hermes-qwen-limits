"""Лимиты подписки Qwen Plus для статус-бара. Вер. 3.

GET /api/plugins/qwen-limits/usage[?refresh=1] ->
    {level, windows: [{id, used_percent, resets_at_ms}], low, status,
     resets_available, reset_expires_at_ms, token_source, updated_at, error?, stale_token?}

Источник данных — приватные эндпоинты веб-приложения chat.qwen.ai
(официального API квоты у подписки нет, см. docs/design/qwen-subscription.md в QwenLM/qwen-code):
  GET  https://sg-entitlement.qwen.com/api/entitlement/agent/usage
        data: {status, remainingPercent, resetAt (мс), memberType, lowCredits{...}}
  GET  https://sg-entitlement.qwen.com/api/entitlement/reset_card/remain
        data: {coupons: [{status: UNUSED, gmtExpire (мс), ...}]}
  POST https://sg-member.qwen.com/api/member/level/query
        data: {memberType, memberName, expireTime, productId}

Авторизация — короткоживущий (15 мин) JWT веб-сессии chat.qwen.ai. Два пути:
  1. Приложение Qwen или вкладка браузера запущены — берём самый свежий живой
     access JWT из их leveldb WAL-логов (значения открытым текстом):
       %APPDATA%/Qwen/Local Storage/leveldb
       %LOCALAPPDATA%/Google/Chrome/User Data/Default/Local Storage/leveldb
  2. Ничего не запущено — сами обновляем сессию: refresh-cookie (30 дней,
     plaintext-колонка value в Cookies-базе приложения, пока оно закрыто)
     отправляется в GET https://auth.qwen.ai/api/v2/auths/refresh.
     Ротации нет: сервер возвращает тот же refresh_token, приложение не разлогинивается.
     Полученный access JWT живёт только в памяти процесса.
Токены наружу (в окно) не отдаются: уходят только проценты и времена сброса.
Оба пути пусты (cookie истёк/удалён, вход не выполнен) — ошибка no_token.
"""

import base64
import glob
import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from fastapi import APIRouter

router = APIRouter()

ENTITLEMENT = "https://sg-entitlement.qwen.com"
MEMBER = "https://sg-member.qwen.com"
AUTH_REFRESH = "https://auth.qwen.ai/api/v2/auths/refresh"
PARAMS = "?biz_id=ai_qwen&chat_client=h5&fr=pc&pr=qwen-i18n&la=ru-RU&tz=Asia%2FYekaterinburg"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
# Версия фронтенда chat.qwen.ai: сервер требует заголовки source и Version.
FE_VERSION = "0.3.54"
CACHE_TTL = 60
JWT_RE = re.compile(rb"eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")

# На машине могут стоять прокси-переменные (VPN/туннель) — они уводят запросы
# sg-*.qwen.com и auth.qwen.ai на WAF-челлендж. Ходим напрямую, независимо от окружения.
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

LOCK = threading.Lock()
CACHE = {"ts": 0.0, "data": None}
# Access JWT, полученный собственным refresh: только в памяти, на диск не пишется.
MINTED = {"token": None, "exp": 0.0}


def _ls_dirs():
    la = os.environ.get("LOCALAPPDATA", str(Path.home()))
    ro = os.environ.get("APPDATA", str(Path.home()))
    return [
        ("qwen-app", os.path.join(ro, "Qwen", "Local Storage", "leveldb")),
        ("chrome-default", os.path.join(la, r"Google\Chrome\User Data\Default\Local Storage", "leveldb")),
    ]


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


def _refresh_cookie():
    """Refresh-cookie приложения Qwen (plaintext value). Пока приложение
    запущено, Cookies-база заблокирована — возвращаем None, это нормально:
    в этом случае живой access JWT есть в leveldb."""
    ro = os.environ.get("APPDATA", str(Path.home()))
    p = os.path.join(ro, "Qwen", "Network", "Cookies")
    if not os.path.isfile(p):
        return None
    uri = Path(p).as_uri()
    for suffix in ("?mode=ro", "?immutable=1"):
        try:
            con = sqlite3.connect(uri + suffix, uri=True, timeout=2)
            try:
                row = con.execute(
                    "SELECT value FROM cookies WHERE host_key='.qwen.ai' AND name='refresh_token'"
                ).fetchone()
            finally:
                con.close()
        except sqlite3.Error:
            continue
        if row and row[0]:
            d = _payload(row[0])
            if d and d.get("type") == "refresh_token" and isinstance(d.get("exp"), (int, float)) and d["exp"] > time.time():
                return row[0]
        return None
    return None


def _mint_access(force: bool = False):
    """Обновить веб-сессию через refresh-cookie. Возвращает (token, exp)."""
    now = time.time()
    if not force and MINTED["token"] and MINTED["exp"] - now > 60:
        return MINTED["token"], MINTED["exp"]
    rt = _refresh_cookie()
    if not rt:
        return None, 0.0
    offset = time.localtime().tm_gmtoff
    sign = "+" if offset >= 0 else "-"
    hh, mm = divmod(abs(offset) // 60, 60)
    tz = time.strftime("%a %b %d %Y %H:%M:%S", time.localtime()) + f" GMT{sign}{hh:02d}{mm:02d}"
    req = urllib.request.Request(AUTH_REFRESH, method="GET")
    for k, v in {
        "User-Agent": UA,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Cookie": f"refresh_token={rt}",
        "Origin": "https://chat.qwen.ai",
        "Referer": "https://chat.qwen.ai/",
        "x-request-origin": "https://chat.qwen.ai",
        "X-Request-Id": str(uuid.uuid4()),
        "Timezone": tz,
        "Version": FE_VERSION,
        "source": "web",
    }.items():
        req.add_header(k, v)
    try:
        with OPENER.open(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
        if raw.lstrip().startswith("<"):
            return None, 0.0
        d = json.loads(raw)
    except Exception:  # noqa: BLE001 - сеть/разбор: чип покажет причину
        return None, 0.0
    data = d.get("data") or {}
    at = data.get("access_token") if d.get("success") else None
    if not at:
        return None, 0.0
    exp = _jwt_exp(at) or now + 900
    MINTED["token"], MINTED["exp"] = at, float(exp)
    return at, float(exp)


def _best_token():
    """Самый свежий живой access JWT из локальных хранилищ: (token, source, exp)."""
    now = time.time()
    best = (0.0, None, None)
    horizon = now + 90 * 24 * 3600
    for source, lsdir in _ls_dirs():
        if not os.path.isdir(lsdir):
            continue
        try:
            logs = sorted(glob.glob(os.path.join(lsdir, "*.log")), key=os.path.getmtime, reverse=True)[:3]
            for f in logs:
                blob = Path(f).read_bytes()
                for m in JWT_RE.finditer(blob):
                    tok = m.group().decode()
                    exp = _jwt_exp(tok)
                    if exp and now < exp < horizon and exp > best[0]:
                        best = (float(exp), tok, source)
        except OSError:
            continue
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
    if not token or (exp and exp - time.time() < 60):
        minted, mexp = _mint_access()
        if minted and (not exp or mexp > exp):
            token, source, exp = minted, "cookie-refresh", mexp
    if not token:
        return {"error": "no_token", "windows": []}

    result = {"windows": [], "token_source": source}
    usage, err = _usage_call(token)
    if err in ("http_401", "not_logged_in"):
        # Токен протух между поиском и запросом — один повтор со свежим.
        minted, mexp = _mint_access(force=True)
        if minted:
            usage, err = _usage_call(minted)
            if not err:
                token, source, exp = minted, "cookie-refresh", mexp
                result["token_source"] = source
    if err:
        return {"error": err, "windows": [], "token_source": result["token_source"]}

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
