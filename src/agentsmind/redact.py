"""Mask secrets before anything is written to the index or a handoff file.

The list is deliberately broad: a false positive costs a word in a search
snippet, a false negative leaks a key into a database that other agents read.
"""

from __future__ import annotations

import re

_FLAGS = re.IGNORECASE


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


_VAL_TAIL = r"""(?:\\?["']?)\s*[:=]\s*(?:\[\s*)?(?:\\?["']?))([^\s"',;}\]&\\]{4,})"""

# Case-sensitive lowercase secret-field groups (run on `low` when len(low) == len(out))
_SECRET_GROUPS_LOW: list[tuple[tuple[str, ...], re.Pattern[str]]] = [
    (("pass",), re.compile(r"((?:password|passwd|pass)" + _VAL_TAIL)),
    (("pwd",), re.compile(r"(pwd" + _VAL_TAIL)),
    (("secret",), re.compile(r"(secret" + _VAL_TAIL)),
    (("client",), re.compile(r"(client[_-]?id" + _VAL_TAIL)),
    (("key",), re.compile(r"((?:api[_-]?key|apikey|private[_-]?key|privatekey|public[_-]?key|publickey)" + _VAL_TAIL)),
    (("key",), re.compile(r"((?:access|auth|secret|signing|encryption|master|account)[_-]?key" + _VAL_TAIL)),
    (("token",), re.compile(r"(token" + _VAL_TAIL)),
    (("pbk",), re.compile(r"(\bpbk\b" + _VAL_TAIL)),
    (("sid",), re.compile(r"(\bsid\b" + _VAL_TAIL)),
    (("shortid",), re.compile(r"(shortids?" + _VAL_TAIL)),
    (("psk",), re.compile(r"(psk" + _VAL_TAIL)),
    (("пароль",), re.compile(r"(пароль" + _VAL_TAIL)),
    (("токен",), re.compile(r"(токен" + _VAL_TAIL)),
]

_P_PRIV = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
_P_PROXY_LOW = re.compile(r"\b(?:vless|vmess|trojan|ss|ssr|hysteria2?|hy2|tuic|wireguard|wg)://[^\s\"'<>`]+")
_P_URLC_LOW = re.compile(r"(\b[a-z][a-z0-9+.-]*://[^\s:/@\"'<>]+:)([^\s@/\"'<>]+)(@)")
_P_ANT = re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}")
_P_OAI = re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_\-]{20,}")
_P_GH = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})")
_P_GL = re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}")
_P_AWS = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_P_GOOG = re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")
_P_SLACK = re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}")
_P_TG = re.compile(r"\b\d{8,10}:[A-Za-z0-9_\-]{35}\b")
_P_HF = re.compile(r"\bhf_[A-Za-z0-9]{30,}\b")
_P_STRIPE = re.compile(r"\b[sr]k_(?:live|test)_[0-9A-Za-z]{16,}")
_P_GOAUTH = re.compile(r"\b(?:ya29\.[A-Za-z0-9_\-]{20,}|1//0[A-Za-z0-9_\-]{30,}|GOCSPX-[A-Za-z0-9_\-]{20,})")
_P_NPM = re.compile(r"\bnpm_[A-Za-z0-9]{36}\b")
_P_TAVILY = re.compile(r"\btvly-[A-Za-z0-9_\-]{20,}")
# NPM_TOKEN_CI=..., DB_PASSWORD_PROD: ... : the secret word is not the last part of the name.
# Links, paths and references to other variables are left alone.
_P_ENV = re.compile(
    r"""((?:TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|PRIVATE_KEY|ACCESS_KEY|AUTH_KEY)_[A-Z0-9_]+["']?\s*[:=]\s*["']?)"""
    r"""(?!https?://|[$/<{\[]|[A-Za-z]:\\)([^\s"',;}\]&\\]{10,})""")
_P_JWT = re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")
_P_BEARER_LOW = re.compile(r"(\bbearer\s+)([a-z0-9._~+/\-]{16,}=*)")
_P_COOKIE_LOW = re.compile(r"""(\b(?:set-)?cookie(?:\\?["'])?\s*[:=]\s*(?:\\?["'])?)([^\r\n"'\\]*=[^\r\n"'\\]*)""")
_P_UUID_LOW = re.compile(r"""(id["']?\s*[:=]\s*["']?)([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})""")
_P_PASS_RU_LOW = re.compile(r"(паспорт\D{0,30})(\d{2}\s?\d{2}\D{0,15}\d{6})")
_P_SNILS = re.compile(r"\b\d{3}-\d{3}-\d{3}[ -]\d{2}\b")
_P_INN_LOW = re.compile(r"(\bинн\D{0,5})(\d{10}|\d{12})\b")

# Fallback IGNORECASE patterns for rare strings where len(text.lower()) != len(text)
_PATTERNS_FALLBACK: list[tuple[str, re.Pattern[str], int]] = [
    ("private-key", _P_PRIV, 0),
    ("proxy-uri", re.compile(_P_PROXY_LOW.pattern, _FLAGS), 0),
    ("url-credentials", re.compile(_P_URLC_LOW.pattern, _FLAGS), 2),
    ("anthropic-key", _P_ANT, 0),
    ("openai-key", _P_OAI, 0),
    ("github-token", _P_GH, 0),
    ("gitlab-token", _P_GL, 0),
    ("aws-key", _P_AWS, 0),
    ("google-key", _P_GOOG, 0),
    ("slack-token", _P_SLACK, 0),
    ("telegram-bot-token", _P_TG, 0),
    ("hf-token", _P_HF, 0),
    ("jwt", _P_JWT, 0),
    ("stripe-key", _P_STRIPE, 0),
    ("google-oauth", _P_GOAUTH, 0),
    ("npm-token", _P_NPM, 0),
    ("tavily-key", _P_TAVILY, 0),
    ("bearer", re.compile(r"(\bBearer\s+)([A-Za-z0-9._~+/\-]{16,}=*)", _FLAGS), 2),
    ("cookie", re.compile(_P_COOKIE_LOW.pattern, _FLAGS), 2),
    ("secret-field", re.compile(
        r"""((?:password|passwd|pwd|pass|secret|client[_-]?secret|client[_-]?id|"""
        r"""api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|auth[_-]?token|token|"""
        r"""(?:access|auth|secret|signing|encryption|master|account)[_-]?key|"""
        r"""private[_-]?key|privateKey|public[_-]?key|publicKey|\bpbk\b|\bsid\b|shortIds?|psk|пароль|токен)"""
        + _VAL_TAIL, _FLAGS), 2),
    ("secret-field", _P_ENV, 2),
    ("uuid-credential", re.compile(_P_UUID_LOW.pattern, _FLAGS), 2),
    ("passport-ru", re.compile(_P_PASS_RU_LOW.pattern, _FLAGS), 2),
    ("snils", _P_SNILS, 0),
    ("inn", re.compile(_P_INN_LOW.pattern, _FLAGS), 2),
]

_CARD = re.compile(r"\b\d(?:[ -]?\d){12,18}\b")


def _sub_low(out: str, low: str, pat: re.Pattern[str], label: str, group: int) -> tuple[str, str]:
    matches = list(pat.finditer(low))
    if not matches:
        return out, low
    parts: list[str] = []
    pos = 0
    tag = f"[REDACTED:{label}]"
    for m in matches:
        s, e = m.span(group)
        parts.append(out[pos:s])
        parts.append(tag)
        pos = e
    parts.append(out[pos:])
    new_out = "".join(parts)
    return new_out, new_out.lower()


def _mask_cards(out: str) -> str:
    if len(out) < 13:
        return out

    def _card(m: re.Match[str]) -> str:
        digits = re.sub(r"\D", "", m.group(0))
        if 13 <= len(digits) <= 19 and _luhn_ok(digits) and len(set(digits)) >= 2:
            return "[REDACTED:card]"
        return m.group(0)

    return _CARD.sub(_card, out)


def _redact_fallback(text: str) -> str:
    out = text
    for label, pattern, group in _PATTERNS_FALLBACK:
        if group == 0:
            out = pattern.sub(f"[REDACTED:{label}]", out)
        else:
            def _sub(m: re.Match[str], label=label, group=group) -> str:
                start, end = m.span(group)
                s0 = m.start(0)
                whole = m.group(0)
                return whole[: start - s0] + f"[REDACTED:{label}]" + whole[end - s0:]
            out = pattern.sub(_sub, out)
    return _mask_cards(out)


def redact(text: str) -> str:
    if not text:
        return text
    out = text
    low = out.lower()
    if len(low) != len(out):
        return _redact_fallback(text)

    if "PRIVATE KEY-----" in out:
        new = _P_PRIV.sub("[REDACTED:private-key]", out)
        if new is not out:
            out, low = new, new.lower()
    if "://" in out:
        out, low = _sub_low(out, low, _P_PROXY_LOW, "proxy-uri", 0)
        if "@" in out:
            out, low = _sub_low(out, low, _P_URLC_LOW, "url-credentials", 2)
    if "sk-" in out:
        if "sk-ant-" in out:
            new = _P_ANT.sub("[REDACTED:anthropic-key]", out)
            if new is not out:
                out, low = new, new.lower()
        new = _P_OAI.sub("[REDACTED:openai-key]", out)
        if new is not out:
            out, low = new, new.lower()
    if "_" in out and ("gh" in out or "github_pat_" in out):
        new = _P_GH.sub("[REDACTED:github-token]", out)
        if new is not out:
            out, low = new, new.lower()
    if "glpat-" in out:
        new = _P_GL.sub("[REDACTED:gitlab-token]", out)
        if new is not out:
            out, low = new, new.lower()
    if "AKIA" in out or "ASIA" in out:
        new = _P_AWS.sub("[REDACTED:aws-key]", out)
        if new is not out:
            out, low = new, new.lower()
    if "AIza" in out:
        new = _P_GOOG.sub("[REDACTED:google-key]", out)
        if new is not out:
            out, low = new, new.lower()
    if "xox" in out:
        new = _P_SLACK.sub("[REDACTED:slack-token]", out)
        if new is not out:
            out, low = new, new.lower()
    if ":" in out and len(out) >= 44:
        new = _P_TG.sub("[REDACTED:telegram-bot-token]", out)
        if new is not out:
            out, low = new, new.lower()
    if "hf_" in out:
        new = _P_HF.sub("[REDACTED:hf-token]", out)
        if new is not out:
            out, low = new, new.lower()
    if "eyJ" in out:
        new = _P_JWT.sub("[REDACTED:jwt]", out)
        if new is not out:
            out, low = new, new.lower()
    if "k_live_" in out or "k_test_" in out:
        new = _P_STRIPE.sub("[REDACTED:stripe-key]", out)
        if new is not out:
            out, low = new, new.lower()
    if "ya29." in out or "1//0" in out or "GOCSPX-" in out:
        new = _P_GOAUTH.sub("[REDACTED:google-oauth]", out)
        if new is not out:
            out, low = new, new.lower()
    if "npm_" in out:
        new = _P_NPM.sub("[REDACTED:npm-token]", out)
        if new is not out:
            out, low = new, new.lower()
    if "tvly-" in out:
        new = _P_TAVILY.sub("[REDACTED:tavily-key]", out)
        if new is not out:
            out, low = new, new.lower()
    if "bearer" in low:
        out, low = _sub_low(out, low, _P_BEARER_LOW, "bearer", 2)
    if "cookie" in low and "=" in out:
        out, low = _sub_low(out, low, _P_COOKIE_LOW, "cookie", 2)
    if ":" in out or "=" in out:
        for hints, pat in _SECRET_GROUPS_LOW:
            if any(h in low for h in hints):
                out, low = _sub_low(out, low, pat, "secret-field", 2)
        if any(h in out for h in ("TOKEN_", "SECRET_", "PASSWORD_", "PASSWD_", "_KEY_")):
            out, low = _sub_low(out, out, _P_ENV, "secret-field", 2)
        if "-" in out and "id" in low and len(out) >= 38:
            out, low = _sub_low(out, low, _P_UUID_LOW, "uuid-credential", 2)
    if "паспорт" in low:
        out, low = _sub_low(out, low, _P_PASS_RU_LOW, "passport-ru", 2)
    if "-" in out and len(out) >= 14:
        new = _P_SNILS.sub("[REDACTED:snils]", out)
        if new is not out:
            out = new
    if "инн" in low:
        out, low = _sub_low(out, low, _P_INN_LOW, "inn", 2)
    return _mask_cards(out)
