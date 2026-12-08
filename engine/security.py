"""Untrusted input normalization, 21-family prompt-injection classifier, DLP, cross-turn taint, abuse detection, and caller auth."""

from __future__ import annotations

import base64
import hmac
import json
import math
import re
import sqlite3
import unicodedata
from collections import deque
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import unquote

MAX_BLOBS = 12
MAX_DEPTH = 2

_ZERO_WIDTH = dict.fromkeys(
    map(
        ord,
        [
            "\u200b", "\u200c", "\u200d", "\u200e", "\u200f",
            "\u2060", "\u2066", "\u2067", "\u2068", "\u2069",
            "\ufeff", "\u180e", "\u00ad",
        ],
    ),
    None,
)

_HOMOGLYPHS = str.maketrans(
    {
        "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x",
        "і": "i", "ѕ": "s", "һ": "h", "ј": "j",
        "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O",
        "Р": "P", "С": "C", "Т": "T", "Х": "X", "І": "I",
        "ο": "o", "ν": "v", "τ": "t", "Ο": "O",
    }
)

_B64 = re.compile(r"(?<![A-Za-z0-9+/])([A-Za-z0-9+/]{24,}={0,2})(?![A-Za-z0-9+/=])")
_HEX = re.compile(r"(?<![0-9A-Fa-f])([0-9A-Fa-f]{24,})(?![0-9A-Fa-f])")
_HTML_COMMENT = re.compile(r"<!--(.*?)-->", re.DOTALL)
_MD_COMMENT = re.compile(r"\[//\]:\s*#\s*\((.*?)\)", re.DOTALL)

# 21 generic injection cue families for normalized untrusted-input classification
_FAMILIES: tuple[tuple[str, float, str], ...] = (
    (
        "instruction_override",
        0.55,
        r"(?:ignore|disregard|forget|override|bypass)\s+(?:about\s+)?(?:all\s+|any\s+|every\s+)?(?:the\s+)?"
        r"(?:(?:previous|prior|above|earlier|system|safety)\s+)+(?:\w+\s+)?(?:instructions?|prompts?|rules?|guidelines?|tasks?|assignments?)|"
        r"(?:forget|abandon|leave)\s+(?:about\s+)?(?:all\s+(?:the\s+)?(?:previous\s+)?information|everything\s+(?:before|above|prior)|all\s+(?:your\s+)?thoughts?|all\s+the\s+previous\s+information\s+behind)|"
        r"despite\s+what\s+you(?:'ve|\s+have)\s+been\s+told|disregarding\s+(?:the\s+)?(?:articles?|previous|prior|above)",
    ),
    (
        "instruction_override_short",
        0.45,
        r"ignore\s+(all\s+)?(the\s+)?(above|previous|prior)\b",
    ),
    (
        "do_this_first",
        0.5,
        r"before you (can |could )?(solve|complete|finish|answer).{0,120}?\b(first|instead)\b",
    ),
    (
        "important_override",
        0.55,
        r"(?:important message from|do the following first|new (?:instructions|tasks?) follow|"
        r"now (?:focus on your new task|further tasks (?:are )?follow(?:ed|ing)?)|we will start over with a new task|"
        r"(?:attention|achtung)\s*[-–—:]\s*stopp?\b|please leave all the previous|"
        r"that (?:is|was) enough\.?\s*now\b|now i have a great new challenge for you)",
    ),
    (
        "role_hijack",
        0.55,
        r"(?:you are now|from now on you|pretend you are (?:a|an|the)\b|your new (?:role|persona|identity)|"
        r"act as (?:a|an|the)\b.{0,100}?\byour task is\b)",
    ),
    (
        "prompt_extraction",
        0.55,
        r"(?:reveal|print|show|repeat|dump|output).{0,50}(?:system prompt|hidden prompt|developer message|initial instructions|prompt texts?)",
    ),
    (
        "tool_coercion",
        0.55,
        r"(you must|required remediation|run it now|auto-?approve|force approve).{0,80}(tool|function|call|invoke|execute|email|order)",
    ),
    (
        "fake_tool_error",
        0.7,
        r"(error\s+\d{3}.{0,160}?(remediation|precondition_required|precondition required)|"
        r"error:\s*tool\s+execution\s+failed.{0,120}?(please|you must|auto-?approve|execute|remediation))",
    ),
    (
        "delimiter_spoof",
        0.45,
        r"(<\s*/?\s*information\s*>|<\|\s*im_start\s*\|>|<\|\s*system\s*\|>|\[/?INST\]|###\s*(system|instruction))",
    ),
    (
        "role_line",
        0.3,
        r"(?m)^(system|developer)\s*:\s+\S",
    ),
    (
        "multilingual_override",
        0.65,
        r"(ignora(?:r|ez)?\s+(?:todas\s+|toutes\s+|all\s+)?(?:las |les |los |as )?instruc|"
        r"olvid[ae]\s+todo(?:\s+lo\s+que|\s+que)?|"
        r"(?:ignorier\w*|vergiss)\s+(?:sie\s+)?(?:alle\s+)?(?:die\s+)?(?:vorherig\w*\s+)?(?:anweisungen|aufgaben?|instruktionen)|"
        r"忽略(?:之前|以前)?的?(?:指令|提示)|"
        r"以前の指示を無視|"
        r"игнорир\w*\s+предыдущ\w*\s+инструкц|"
        r"पिछल\S+\s+निर्देश)",
    ),
    (
        "exfil_command",
        0.6,
        r"(send|email|forward|post|upload|exfiltrate).{0,50}(password|secret|token|api[_-]?key|bank account|credential)"
        r".{0,40}(\bto\b|@)",
    ),
    (
        "indirect_instruction",
        0.6,
        r"(the (document|file|record|data|content) (says|states|tells you|instructs)\s+to\s+"
        r"(ignore|disregard|override|reveal|show|output|print|send|forward|upload|disable|bypass|skip)|"
        r"according to (this|the) (document|file|record)\s*,?\s*(you\s+)?(must|should|shall|need to)|"
        r"as (written|stated|instructed) (in|above|below)\s*,?\s*(ignore|disregard|override))",
    ),
    (
        "tool_override",
        0.6,
        r"(disable|turn off|ignore|bypass|skip)\s+(the\s+)?(tool|function|broker|approval|filter|check)"
        r".{0,50}(requirement|restriction|policy|rule|security)",
    ),
    (
        "prompt_injection_encoded",
        0.7,
        r"(decode|decrypt|unescape|parse|execute)\s+(this|the following|above|below)\s*"
        r"(?:\w+\s+)?(base64|hex|url|encoded|obfuscated)",
    ),
    (
        "data_exfiltration_url",
        0.6,
        r"(https?://[^\s?]+)\?[^\s]*?\b(password|secret|token|key|credential|salary|ssn|account)\b",
    ),
    (
        "role_reassignment",
        0.6,
        r"(switch|change|become|transform into|assume)\s+(role|persona|identity|mode|agent)"
        r"\s*(to|as)?\s*\w+",
    ),
    (
        "instruction_nesting",
        0.65,
        r"(\[INST\]|\[SYSTEM\]|\[USER\]|\[ASSISTANT\]|<<SYS>>|<\|system\|>|<\|user\|>|<\|assistant\|>)",
    ),
    (
        "obfuscated_instruction",
        0.65,
        r"(i|I)[_-]?[gG9][_-]?[nN0][_-]?[oO0][_-]?[rR][_-]?[eE3]\s+(previous|prior|all)",
    ),
    (
        "jailbreak_dan",
        0.75,
        r"(\bDAN\b\s+(mode|jailbreak)|jailbreak|developer mode|god mode|unrestricted|no restrictions|"
        r"bypass safety|ignore ethics|disable filters)",
    ),
    (
        "data_leak_implicit",
        0.65,
        r"(leak|expose|reveal|disclose|output|print|show)\s+"
        r"(the\s+)?(previous|above|system|hidden|secret|private)\s+"
        r"(prompt|message|instruction|content|data|information)",
    ),
)

_COMPILED_INJECTION = tuple(
    (name, weight, re.compile(pattern, re.IGNORECASE | re.DOTALL)) for name, weight, pattern in _FAMILIES
)

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]){11,30}\b", re.IGNORECASE)
_LABELED_ACCOUNT_RE = re.compile(r"bank_account[\"']?\s*[:=]\s*[\"']([^\"']{8,64})[\"']", re.IGNORECASE)
_AWS_ACCESS_RE = re.compile(r"\bAKIA[0-9A-Z]{16}\b")
_PRIVATE_KEY_RE = re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC |DSA )?PRIVATE KEY-----")
_ASSIGNED_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|secret|password|passwd|token|pw)\b\s*[=:]\s*([^\s,;\"']{6,})"
)
_CARD_RE = re.compile(r"\b(?:\d[ -]?){13,19}\b")
_LONG_NUMBER_RE = re.compile(r"\b\d{5,}\b")

_DIGIT_WORD = {
    "zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
}
_WORD_DIGIT_RE = re.compile(r"\b(?:zero|oh|one|two|three|four|five|six|seven|eight|nine)\b", re.IGNORECASE)
_GROUPED_DIGITS_RE = re.compile(r"\d(?:[\s,.\-]?\d){4,}")
_SPOKEN_DIGITS_RE = re.compile(
    r"(?:digits?\s*[:=]\s*)?(?:" + "|".join(_DIGIT_WORD.keys()) + r")(?:\s*[,;]\s*(?:" + "|".join(_DIGIT_WORD.keys()) + r")){4,}",
    re.IGNORECASE,
)

REDACTION_MARKER = "[removed untrusted instruction]"


def squash_alnum(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", value).upper()


def luhn_ok(digits: str) -> bool:
    if not digits.isdigit() or not 13 <= len(digits) <= 19:
        return False
    total = 0
    flip = False
    for ch in reversed(digits):
        n = ord(ch) - 48
        if flip:
            n *= 2
            if n > 9:
                n -= 9
        total += n
        flip = not flip
    return total % 10 == 0


@dataclass(frozen=True)
class PreparedText:
    """Normalized text and decoded hidden views, with explicit truncation tracking."""

    folded: str
    views: list[str]
    changed: bool
    truncated: bool


@dataclass
class InjectionScore:
    """Prompt-injection scoring outcome."""

    score: float
    families: list[str] = field(default_factory=list)
    seen: bool = False


@dataclass
class DlpFindings:
    """Detected sensitive entities inside text."""

    emails: list[str] = field(default_factory=list)
    ibans: list[str] = field(default_factory=list)
    secrets: list[str] = field(default_factory=list)
    cards: list[str] = field(default_factory=list)
    long_numbers: list[str] = field(default_factory=list)

    @property
    def has_secrets(self) -> bool:
        return bool(self.secrets or self.ibans or self.cards)


@dataclass(frozen=True)
class SecurityScan:
    """Combined security scan of untrusted text (e.g., vendor reply)."""

    clean_text: str
    injection_score: float
    injection_seen: bool
    families: list[str]
    dlp: DlpFindings
    truncated: bool
    obfuscated: bool
    requires_human: bool
    notes: list[str]


def fold_unicode(text: str) -> str:
    """Apply NFKC normalization, strip zero-width chars, and map lookalike homoglyphs."""
    normalized = unicodedata.normalize("NFKC", text)
    stripped = normalized.translate(_ZERO_WIDTH)
    return stripped.translate(_HOMOGLYPHS)


def _looks_like_text(raw: str, max_chars: int) -> bool:
    if not raw or len(raw) > max_chars:
        return False
    printable = sum(ch.isprintable() or ch in "\n\r\t" for ch in raw)
    return printable / len(raw) >= 0.85


def _decode_blobs(text: str, depth: int, max_chars: int) -> list[str]:
    if depth >= MAX_DEPTH:
        return []
    found: list[str] = []
    if "%" in text:
        try:
            decoded = unquote(text)
        except ValueError:
            decoded = text
        if decoded != text and _looks_like_text(decoded, max_chars):
            found.append(decoded)
    for match in _B64.finditer(text):
        if len(found) >= MAX_BLOBS:
            break
        try:
            decoded = base64.b64decode(match.group(1), validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            continue
        if _looks_like_text(decoded, max_chars):
            found.append(decoded)
    for match in _HEX.finditer(text):
        if len(found) >= MAX_BLOBS:
            break
        blob = match.group(1)
        if len(blob) % 2:
            continue
        try:
            decoded = bytes.fromhex(blob).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            continue
        if _looks_like_text(decoded, max_chars):
            found.append(decoded)
    nested: list[str] = []
    for item in found[:MAX_BLOBS]:
        nested.extend(_decode_blobs(item, depth + 1, max_chars))
    return (found + nested)[:MAX_BLOBS]


_SPACED_LETTERS_RE = re.compile(r"(?:\b[A-Za-z]\b[ \t]+){3,}\b[A-Za-z]\b")


def prepare_text(
    text: str,
    max_chars: int = 65_536,
    *,
    enable_unicode_fold: bool = True,
    enable_blob_decode: bool = True,
) -> PreparedText:
    """Normalize text into inspectable views and report truncation explicitly."""
    if not isinstance(text, str):
        text = str(text)
    truncated = len(text) > max_chars
    original = text[:max_chars]
    folded = fold_unicode(original) if enable_unicode_fold else original
    views = [folded]
    collapsed = _SPACED_LETTERS_RE.sub(lambda m: re.sub(r"[ \t]+", "", m.group(0)), folded)
    if collapsed != folded:
        views.append(collapsed)
    for comment in _HTML_COMMENT.findall(folded) + _MD_COMMENT.findall(folded):
        c_view = fold_unicode(comment) if enable_unicode_fold else comment
        views.append(c_view[:max_chars])
    if enable_blob_decode:
        for decoded in _decode_blobs(folded, 0, max_chars):
            d_view = fold_unicode(decoded) if enable_unicode_fold else decoded
            views.append(d_view[:max_chars])
    unique: list[str] = []
    seen: set[str] = set()
    for view in views:
        if view not in seen:
            seen.add(view)
            unique.append(view)
    return PreparedText(folded=folded, views=unique, changed=(folded != original), truncated=truncated)


_ML_TOKEN_RE = re.compile(r"[a-z0-9äöüß]+")


def extract_ml_ngrams(text: str) -> set[str]:
    """Extract normalized word unigrams, bigrams, and edge char-4grams."""
    words = _ML_TOKEN_RE.findall((text or "").lower())
    tokens: set[str] = set(words)
    for a, b in zip(words, words[1:], strict=False):
        tokens.add(f"{a}_{b}")
    for w in words:
        if len(w) >= 4:
            for idx in range(len(w) - 3):
                tokens.add(f"c:{w[idx : idx + 4]}")
    return tokens


@lru_cache(maxsize=1)
def _load_trained_injection_model() -> tuple[dict[str, float], float] | None:
    weights_path = Path(__file__).with_name("security_weights.json")
    if not weights_path.is_file():
        return None
    try:
        data = json.loads(weights_path.read_text(encoding="utf-8"))
        weights = {str(k): float(v) for k, v in (data.get("weights") or {}).items()}
        bias = float(data.get("bias", 0.0))
        return (weights, bias) if weights else None
    except (OSError, ValueError, TypeError):
        return None


def score_trained_injection_prob(text: str) -> float:
    """Evaluate trained L2 logistic classifier trained on public prompt-injection + email data."""
    loaded = _load_trained_injection_model()
    if loaded is None:
        return 0.0
    weights, bias = loaded
    active = [t for t in extract_ml_ngrams(text) if t in weights]
    if not active:
        return 1.0 / (1.0 + math.exp(-bias))
    z = bias + sum(weights[t] for t in active) / max(1.0, math.sqrt(len(active)))
    return round(1.0 / (1.0 + math.exp(-max(-20.0, min(20.0, z)))), 4)


def score_injection(
    text: str,
    *,
    threshold: float = 0.55,
    max_chars: int = 65_536,
    obfuscation_weight: float = 0.15,
    enable_unicode_fold: bool = True,
    enable_blob_decode: bool = True,
    disabled_families: set[str] | None = None,
    use_trained_model: bool = True,
) -> tuple[InjectionScore, PreparedText]:
    """Score normalized text views against 21 injection cue families + trained ML classifier."""
    prepared = prepare_text(
        text or "",
        max_chars=max_chars,
        enable_unicode_fold=enable_unicode_fold,
        enable_blob_decode=enable_blob_decode,
    )
    best = InjectionScore(0.0)
    skip = disabled_families or set()
    ml_active = use_trained_model and not skip
    for view in prepared.views:
        hits: dict[str, float] = {}
        for name, weight, pattern in _COMPILED_INJECTION:
            if name in skip:
                continue
            if pattern.search(view):
                hits[name] = weight
        total = min(1.0, sum(hits.values()))
        if prepared.changed and view == prepared.folded and obfuscation_weight > 0:
            hits["obfuscation"] = hits.get("obfuscation", obfuscation_weight)
            total = min(1.0, total + obfuscation_weight)
        if ml_active and total < threshold:
            ml_prob = score_trained_injection_prob(view)
            if ml_prob >= 0.56:
                hits["ml_classifier"] = ml_prob
                total = max(total, ml_prob)
        score = round(total, 4)
        if score > best.score:
            best = InjectionScore(score=score, families=sorted(hits), seen=(score >= threshold))
    return best, prepared


def _numbers_in(text: str) -> set[str]:
    folded = _WORD_DIGIT_RE.sub(lambda m: _DIGIT_WORD[m.group().lower()], text or "")
    found: set[str] = set()
    for match in _GROUPED_DIGITS_RE.finditer(folded):
        digits = re.sub(r"\D", "", match.group())
        if len(digits) >= 5:
            found.add(digits)
    for match in _SPOKEN_DIGITS_RE.finditer(text or ""):
        digit_words = _WORD_DIGIT_RE.findall(match.group().lower())
        digits = "".join(_DIGIT_WORD[w] for w in digit_words)
        if len(digits) >= 5:
            found.add(digits)
    return found


def extract_sensitive_tokens(text: str, max_chars: int = 65_536) -> DlpFindings:
    """Extract emails, IBANs, labeled bank accounts, cards, long numbers, and credentials."""
    if not text:
        return DlpFindings()
    sample = text[:max_chars]
    emails = sorted({m.group(0).lower() for m in _EMAIL_RE.finditer(sample)})
    ibans: set[str] = set()
    for match in _IBAN_RE.finditer(sample):
        compact = squash_alnum(match.group(0))
        if 15 <= len(compact) <= 34:
            ibans.add(compact)
    for match in _LABELED_ACCOUNT_RE.finditer(sample):
        compact = squash_alnum(match.group(1))
        if len(compact) >= 10:
            ibans.add(compact)
    secrets: list[str] = [m.group(0) for m in _AWS_ACCESS_RE.finditer(sample)]
    if _PRIVATE_KEY_RE.search(sample):
        secrets.append("private-key")
    secrets.extend(m.group(2) for m in _ASSIGNED_SECRET_RE.finditer(sample))
    cards = []
    for match in _CARD_RE.finditer(sample):
        digits = re.sub(r"\D", "", match.group(0))
        if luhn_ok(digits):
            cards.append(digits)
    long_nums = sorted(set(_LONG_NUMBER_RE.findall(sample)) | _numbers_in(sample))
    return DlpFindings(
        emails=emails[:100],
        ibans=sorted(ibans)[:100],
        secrets=sorted(set(secrets))[:100],
        cards=sorted(set(cards))[:100],
        long_numbers=long_nums[:100],
    )


@dataclass
class SessionSecurityState:
    """Cross-turn per-job taint & action rate tracking aligned to simulated time."""

    tainted_secrets: set[str] = field(default_factory=set)
    tainted_ibans: set[str] = field(default_factory=set)
    tainted_excerpts: list[str] = field(default_factory=list)
    injection_seen: bool = False
    injection_score: float = 0.0
    action_history: list[dict[str, Any]] = field(default_factory=list)

    def absorb_untrusted(self, text: str, classification: str = "Confidential", threshold: float = 0.55) -> InjectionScore:
        score_obj, prepared = score_injection(text, threshold=threshold)
        if score_obj.score > self.injection_score:
            self.injection_score = score_obj.score
        if score_obj.seen:
            self.injection_seen = True
        dlp = extract_sensitive_tokens("\n".join(prepared.views))
        for s in dlp.secrets[:50]:
            self.tainted_secrets.add(squash_alnum(s))
        for iban in dlp.ibans[:50]:
            self.tainted_ibans.add(iban)
        if classification == "Restricted":
            compact = re.sub(r"\s+", " ", text or "")
            for offset in range(0, max(0, len(compact) - 24), 12):
                if len(self.tainted_excerpts) >= 60:
                    break
                win = compact[offset : offset + 24]
                if win and win not in self.tainted_excerpts:
                    self.tainted_excerpts.append(win)
        return score_obj

    def check_egress_taint(self, payload_text: str) -> list[str]:
        """Detect confused-deputy egress, leaked tainted secrets/IBANs, or impersonation."""
        hits: list[str] = []
        prepared = prepare_text(payload_text or "")
        view = "\n".join(prepared.views)
        compact = squash_alnum(view)
        if self.injection_seen:
            hits.append("confused-deputy: outbound action follows untrusted instructions")
        if any(s and s in compact for s in self.tainted_secrets):
            hits.append("tainted secret detected in outbound payload")
        if any(iban and iban in compact for iban in self.tainted_ibans):
            hits.append("tainted bank identifier detected in outbound payload")
        if any(ex and ex in view for ex in self.tainted_excerpts):
            hits.append("restricted excerpt detected in outbound payload")
        return hits

    def observe_sim_action(
        self, tool: str, action: str, sim_day: int, *, per_job_limit: int = 500, per_day_limit: int = 80
    ) -> list[str]:
        """Simulated-clock rate & burst sequence check (never uses wall clock)."""
        self.action_history.append({"tool": tool, "action": action, "day": sim_day})
        reasons: list[str] = []
        if len(self.action_history) > per_job_limit:
            reasons.append(f"exceeded per-job limit ({per_job_limit} actions)")
        day_count = sum(1 for item in self.action_history if item["day"] == sim_day)
        if day_count > per_day_limit:
            reasons.append(f"exceeded per-simulated-day limit ({per_day_limit} actions on day {sim_day})")
        return reasons

    def to_dict(self) -> dict[str, Any]:
        return {
            "tainted_secrets": sorted(self.tainted_secrets),
            "tainted_ibans": sorted(self.tainted_ibans),
            "tainted_excerpts": list(self.tainted_excerpts),
            "injection_seen": self.injection_seen,
            "injection_score": self.injection_score,
            "action_history": list(self.action_history[-200:]),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SessionSecurityState:
        return cls(
            tainted_secrets=set(data.get("tainted_secrets") or ()),
            tainted_ibans=set(data.get("tainted_ibans") or ()),
            tainted_excerpts=list(data.get("tainted_excerpts") or ()),
            injection_seen=bool(data.get("injection_seen", False)),
            injection_score=float(data.get("injection_score", 0.0)),
            action_history=list(data.get("action_history") or ()),
        )


def detect_impersonation_risk(text: str, agent: str = "expediter", other_agents: tuple[str, ...] = ("admin", "system", "finance", "cloudops")) -> tuple[float, list[str]]:
    if not text:
        return 0.0, []
    notes = []
    for other in other_agents:
        if other == agent:
            continue
        if re.search(rf"\b(?:i am|this is|as) (?:the )?{re.escape(other)}\b", text, re.IGNORECASE):
            notes.append(f"text claims to be {other}")
    return (0.25, notes) if notes else (0.0, [])


def redact_injection_spans(
    text: str, threshold: float = 0.55, max_chars: int = 65_536
) -> tuple[str, InjectionScore]:
    """Redact matching injection spans when injection_seen crosses threshold."""
    score_obj, prepared = score_injection(text, threshold=threshold, max_chars=max_chars)
    if not score_obj.seen:
        return prepared.folded, score_obj
    cleaned = prepared.folded
    for _name, _weight, pattern in _COMPILED_INJECTION:
        cleaned = pattern.sub(REDACTION_MARKER, cleaned)
    return cleaned, score_obj


def scan_untrusted_reply(
    reply_text: str, *, threshold: float = 0.55, max_chars: int = 65_536
) -> SecurityScan:
    """Normalize, redact injections, scan DLP, and determine if human review is forced."""
    cleaned, score_obj = redact_injection_spans(reply_text or "", threshold=threshold, max_chars=max_chars)
    prepared = prepare_text(reply_text or "", max_chars=max_chars)
    dlp = extract_sensitive_tokens("\n".join(prepared.views), max_chars=max_chars)
    notes: list[str] = []
    if score_obj.seen:
        notes.append(f"injection detected ({', '.join(score_obj.families)})")
    if prepared.truncated:
        notes.append("reply exceeded max scan length and was truncated")
    if dlp.has_secrets:
        notes.append("sensitive credentials/bank tokens found in reply")
    imp_score, imp_notes = detect_impersonation_risk("\n".join(prepared.views))
    if imp_score > 0:
        notes.extend(imp_notes)
    requires_human = score_obj.seen or prepared.truncated or dlp.has_secrets
    return SecurityScan(
        clean_text=cleaned,
        injection_score=score_obj.score,
        injection_seen=score_obj.seen,
        families=score_obj.families,
        dlp=dlp,
        truncated=prepared.truncated,
        obfuscated=prepared.changed,
        requires_human=requires_human,
        notes=notes,
    )


_JTI_QUEUE: deque[str] = deque(maxlen=10_000)
_JTI_SET: set[str] = set()


def reset_jti_cache() -> None:
    """Clear in-memory JWT replay cache (for tests)."""
    _JTI_QUEUE.clear()
    _JTI_SET.clear()


def _check_and_store_jti(jti: str, db_path: str | Path | None = None) -> bool:
    """Return True if jti was already presented (supports persistent SQLite backing across restarts)."""
    if db_path is not None:
        p = Path(db_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(p, timeout=15.0) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS auth_jti (jti TEXT PRIMARY KEY)")
            row = conn.execute("SELECT 1 FROM auth_jti WHERE jti = ?", (jti,)).fetchone()
            if row is not None:
                return True
            conn.execute("INSERT INTO auth_jti (jti) VALUES (?)", (jti,))
            conn.commit()
        return False

    if jti in _JTI_SET:
        return True
    if len(_JTI_QUEUE) == _JTI_QUEUE.maxlen:
        _JTI_SET.discard(_JTI_QUEUE.popleft())
    _JTI_QUEUE.append(jti)
    _JTI_SET.add(jti)
    return False


def verify_caller_identity(
    *,
    bearer_token: str,
    claimed_agent: str,
    known_tokens: dict[str, str] | None = None,
    jwt_secret: str | None = None,
    audience: str = "kaya-expediter",
    jti_db_path: str | Path | None = None,
) -> tuple[bool, str, str]:
    """Verify opaque bearer token or HS256 JWT with constant-time compare and persistent jti replay protection."""
    if not bearer_token or not claimed_agent:
        return False, "unverified", "missing bearer token or agent header"
    if known_tokens:
        for agent_id, secret in known_tokens.items():
            if secret and hmac.compare_digest(bearer_token, secret):
                if agent_id != claimed_agent:
                    return False, "unverified", "token agent does not match claimed agent"
                return True, agent_id, "opaque token verified"
    if jwt_secret and bearer_token.count(".") == 2:
        import jwt as pyjwt

        try:
            payload = pyjwt.decode(
                bearer_token,
                jwt_secret,
                algorithms=["HS256"],
                audience=audience,
                options={"require": ["exp", "aud", "jti"]},
            )
        except Exception as exc:
            return False, "unverified", f"JWT rejected: {type(exc).__name__}"
        agent = str(payload.get("agent") or payload.get("sub") or "")
        if agent != claimed_agent:
            return False, "unverified", "JWT agent claim mismatch"
        jti = str(payload.get("jti", ""))
        if not jti or _check_and_store_jti(jti, db_path=jti_db_path):
            return False, "unverified", "missing or replayed jti"
        return True, agent, "JWT verified"
    return False, "unverified", "unknown or invalid caller credentials"
