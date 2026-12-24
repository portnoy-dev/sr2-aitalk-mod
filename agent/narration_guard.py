"""Hard check: LLM narration must not contradict the action tag.

If the text contradicts the tag, the text is replaced by a safe deterministic
template for that tag. The tag is kept. The error is returned and logged.
No LLM calls. No game symbols.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, Tuple

# --- очистка утёкших рамок / мета-маркеров (guard gap) ---
_META_PREFIX_RE = re.compile(r'(?i)\bдиалог\.?\s*[:：]?\s*')
_ROLE_PREFIX_RE = re.compile(
    r'(?i)^\s*(?:вы|игрок|пилот\s+\S+|капитан\s+\S+|собеседник)\s*[:：]\s*'
)
_LEAKED_ROLE_LABEL_RE = re.compile(r'(?i)\bвы\s*:\s*')
_HANGUP_NARRATION_RE = re.compile(
    r'(?i)(?:\S+\s+){0,3}завершает\s+разговор'
    r'(?:\s+и\s+отключает\s+канал)?\.?\s*'
)


def clean_leaked_framing(text: str) -> str:
    """Убирает утёкшие рамки: мета-префикс «диалог.», подписи ролей,
    третьеличные ремарки о завершении разговора. Возвращает очищенный текст."""
    text = str(text or '')
    text = _META_PREFIX_RE.sub('', text)
    text = _ROLE_PREFIX_RE.sub('', text)
    text = _LEAKED_ROLE_LABEL_RE.sub('', text)
    text = _HANGUP_NARRATION_RE.sub(' ', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text


strip_leaked_framing = clean_leaked_framing
strip_meta = clean_leaked_framing
clean_text = clean_leaked_framing
strip_leaked = clean_leaked_framing

logger = logging.getLogger("narration_guard")

# Marker lexicons (Russian, lower-case stems/substrings).
TRADE_WORDS = (
    "торг", "товар", "груз", "цен", "купл", "прода", "сделк", "сделку",
    "кредит", "пошлин", "бартер", "ассортимент", "рынок", "оплач",
)
BRIBE_WORDS = (
    "взятк", "откуп", "отступн", "заплат", "плати", "деньг", "монет",
    "мзд", "выкуп", "подкуп",
)
ATTACK_WORDS = (
    "атак", "удар", "огонь", "стрел", "уничтож", "сбить", "бой", "оруж",
    "убить", "взрыв", "ракет", "залп", "потоп", "разнес", "к оружию",
)
ESCAPE_WORDS = (
    "улета", "улет", "прыж", "сбег", "удира", "отступа", "отступлю",
    "отступление", "покида", "ухожу", "уходим", "уйти", "убираюсь",
    "разрываю контакт", "уводит корабль", "уводим корабль",
)
HANGUP_WORDS = (
    "до связи", "конец связи", "завершаю", "отключа", "прощай", "рву связь",
    "конец разговора", "отбой", "закрываю канал", "конец на связи",
)

CONTRASTS: Dict[str, Tuple[str, ...]] = {
    "ATTACK": ("trade", "bribe", "escape", "hangup"),
    "ESCAPE": ("attack", "trade", "bribe"),
    "TRADE": ("attack", "bribe", "escape"),
    "BRIBE_ASK": ("attack", "trade", "escape"),
    "HANGUP": ("attack", "trade", "bribe", "escape"),
    "NEGOTIATE_INTEL": (),
    "NONE": (),
}

LEXICONS = {
    "trade": TRADE_WORDS,
    "bribe": BRIBE_WORDS,
    "attack": ATTACK_WORDS,
    "escape": ESCAPE_WORDS,
    "hangup": HANGUP_WORDS,
}

TEMPLATES: Dict[str, str] = {
    "ATTACK": "{name} открывает огонь и идёт в атаку.",
    "ESCAPE": "{name} уводит корабль из боя и уходит в прыжок.",
    "TRADE": "{name} предлагает обсудить товар и цену сделки.",
    "BRIBE_ASK": "{name} требует заплатить и предлагает откуп.",
    "HANGUP": "{name} завершает разговор и отключает канал.",
    "NEGOTIATE_INTEL": "{name} предлагает обсудить сведения.",
    "NONE": "{name} завершает разговор.",
}

TAG_ALIASES = {
    "BRIBE": "BRIBE_ASK",
    "HELP": "NONE",
}


def normalize_tag(tag: Any) -> str:
    value = str(tag or "NONE").strip().upper()
    value = TAG_ALIASES.get(value, value)
    return value if value in CONTRASTS else "NONE"


def safe_template(tag: Any, ctx: Dict[str, Any] | None = None) -> str:
    key = normalize_tag(tag)
    name = str((ctx or {}).get("who") or "Собеседник").strip() or "Собеседник"
    return TEMPLATES.get(key, TEMPLATES["NONE"]).format(name=name)


def find_contradiction(text: str, tag: Any) -> str | None:
    key = normalize_tag(tag)
    low = str(text or "").lower()
    for group in CONTRASTS.get(key, ()):
        for word in LEXICONS.get(group, ()):
            if word in low:
                return f"{key} vs {group}:{word}"
    return None


def validate_narration(
    text: str,
    tag: Any,
    ctx: Dict[str, Any] | None = None,
) -> Tuple[str, bool, str | None]:
    """Return (text, ok, error). Replace contradicting text with template."""
    key = normalize_tag(tag)
    clean = clean_leaked_framing(str(text or "").strip())
    if not clean:
        err = f"empty_narration:{key}"
        logger.warning("narration guard: %s", err)
        return safe_template(key, ctx), False, err
    if key in ("NONE", "NEGOTIATE_INTEL"):
        return clean, True, None
    hit = find_contradiction(clean, key)
    if hit is None:
        return clean, True, None
    err = f"narration_contradicts_tag:{hit}"
    logger.warning("narration guard: %s; text replaced by safe template for %s", err, key)
    replacement = safe_template(key, ctx)
    replacement = re.sub(r"\s+", " ", replacement).strip()
    return replacement, False, err
