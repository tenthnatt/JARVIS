import asyncio
import contextvars
import gc
import json
import logging
import os
import re
import time
import subprocess
import sys
import signal
import ipaddress
import socket
import html as html_lib
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MethodType

import aiohttp
from aiohttp import web
import discord
from discord.ext import commands
from discord import app_commands

BASE_DIR = Path(__file__).resolve().parent
DICTIONARY_PATH = BASE_DIR / "dictionary.json"
INDEX_PATH = BASE_DIR / "index.html"
JAVIS_VERSION = os.getenv("JAVIS_VERSION", "1.0.34")

# Translation-room configuration. JAVIS translates messages ONLY in channels
# explicitly enabled with /setroom. The configuration is per Discord guild.
TRANSLATION_ROOMS_PATH = BASE_DIR / "translation_rooms.json"
# Render Free uses an ephemeral filesystem, so the local JSON file is only a cache.
# The marker below is stored invisibly in each configured Discord text-channel topic
# so /setroom survives redeploys/restarts without requiring a paid persistent disk.
TRANSLATION_ROOM_TOPIC_MARKER = "\u2063JAVIS_TRANSLATION_ROOM_V1\u2063"
TRANSLATION_ROOMS: dict[str, set[int]] = {}
TRANSLATION_ROOMS_IO_LOCK = asyncio.Lock()
TRANSLATION_ROOM_COMMAND_SYNC_STARTED = False
TRANSLATION_ROOM_COMMAND_SYNC_STATE = "pending"
TRANSLATION_ROOM_COMMAND_SYNC_RETRY_AFTER = 0.0
TRANSLATION_ROOM_PERSISTENCE_STATE = "local_cache_only"

PORT = int(os.getenv("PORT", "10000"))
MAX_INPUT_CHARS = int(os.getenv("MAX_INPUT_CHARS", "1200"))
TRANSLATION_TIMEOUT_SECONDS = int(os.getenv("TRANSLATION_TIMEOUT_SECONDS", "120"))
TRANSLATION_LOCK = asyncio.Lock()

# Keep runtime defaults here as a safety net. start.py sets these before this
# file is imported, and setdefault keeps explicit Render values intact.
os.environ.setdefault("ARGOS_DEVICE_TYPE", "cpu")
os.environ.setdefault("ARGOS_COMPUTE_TYPE", "int8")
os.environ.setdefault("ARGOS_INTER_THREADS", "1")
os.environ.setdefault("ARGOS_INTRA_THREADS", "1")
os.environ.setdefault("ARGOS_BATCH_SIZE", "1")
os.environ.setdefault("ARGOS_BEAM_SIZE", "2")
os.environ["ARGOS_KO_ENGINE"] = "ct2-direct"
os.environ["ARGOS_KO_BEAM_SIZE"] = "2"
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

# Render Free is a 512 MB RAM plan. If a Render Environment Variable
# overrides batch size above 1, clamp it back to 1 to reduce peak RAM.
try:
    _runtime_batch = int(os.getenv("ARGOS_BATCH_SIZE", "1"))
except ValueError:
    _runtime_batch = 1
os.environ["ARGOS_BATCH_SIZE"] = "1"

os.environ.setdefault("ARGOS_CHUNK_TYPE", "MINISBD")
os.environ.setdefault(
    "ARGOS_PACKAGES_DIR",
    os.path.join(os.path.expanduser("~"), ".local", "share", "argos-translate", "packages"),
)
os.environ.setdefault(
    "ARGOS_PACKAGE_INDEX",
    "https://raw.githubusercontent.com/argosopentech/argospm-index/main",
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)


class SuppressUnusedVoiceDependencyWarning(logging.Filter):
    """Hide only optional voice warnings; keep all other Discord logs."""

    _IGNORED = {
        "PyNaCl is not installed, voice will NOT be supported",
        "davey is not installed, voice will NOT be supported",
    }

    def filter(self, record: logging.LogRecord) -> bool:
        return record.getMessage() not in self._IGNORED


logging.getLogger("discord.client").addFilter(SuppressUnusedVoiceDependencyWarning())
log = logging.getLogger("JAVIS")


def _load_translation_rooms_sync() -> None:
    """Load per-guild translation-room IDs from local JSON config."""
    TRANSLATION_ROOMS.clear()
    try:
        if not TRANSLATION_ROOMS_PATH.exists():
            return
        raw = json.loads(TRANSLATION_ROOMS_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("translation_rooms.json must contain an object")
        for guild_id, channel_ids in raw.items():
            if not isinstance(channel_ids, list):
                continue
            cleaned: set[int] = set()
            for channel_id in channel_ids:
                try:
                    parsed = int(channel_id)
                except (TypeError, ValueError):
                    continue
                if parsed > 0:
                    cleaned.add(parsed)
            if cleaned:
                TRANSLATION_ROOMS[str(guild_id)] = cleaned
        log.info(
            "Translation room config loaded | guilds=%d | rooms=%d",
            len(TRANSLATION_ROOMS),
            sum(len(v) for v in TRANSLATION_ROOMS.values()),
        )
    except Exception as exc:
        log.warning("Translation room config load failed safely | %r", exc)


def _save_translation_rooms_sync() -> None:
    """Atomically save the per-guild translation-room IDs."""
    payload = {
        str(guild_id): sorted(int(channel_id) for channel_id in channel_ids)
        for guild_id, channel_ids in TRANSLATION_ROOMS.items()
        if channel_ids
    }
    temp_path = TRANSLATION_ROOMS_PATH.with_suffix(".json.tmp")
    temp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    temp_path.replace(TRANSLATION_ROOMS_PATH)


def _translation_room_ids(guild_id: int) -> set[int]:
    return set(TRANSLATION_ROOMS.get(str(int(guild_id)), set()))


def _is_translation_room_enabled(guild_id: int, channel_id: int) -> bool:
    return int(channel_id) in TRANSLATION_ROOMS.get(str(int(guild_id)), set())


def _translation_room_count() -> int:
    return sum(len(channel_ids) for channel_ids in TRANSLATION_ROOMS.values())


def _topic_has_translation_room_marker(topic: str | None) -> bool:
    return bool(topic and TRANSLATION_ROOM_TOPIC_MARKER in topic)


def _topic_add_translation_room_marker(topic: str | None) -> str | None:
    current = topic or ""
    if _topic_has_translation_room_marker(current):
        return current
    candidate = current + TRANSLATION_ROOM_TOPIC_MARKER
    if len(candidate) > 1024:
        return None
    return candidate


def _topic_remove_translation_room_marker(topic: str | None) -> str:
    current = topic or ""
    if TRANSLATION_ROOM_TOPIC_MARKER not in current:
        return current
    return current.replace(TRANSLATION_ROOM_TOPIC_MARKER, "")


async def _persist_translation_room_marker(channel: discord.TextChannel, *, enabled: bool) -> bool:
    """Persist room selection in the Discord channel topic so it survives Render deploys."""
    global TRANSLATION_ROOM_PERSISTENCE_STATE
    current_topic = channel.topic or ""
    new_topic = (
        _topic_add_translation_room_marker(current_topic)
        if enabled
        else _topic_remove_translation_room_marker(current_topic)
    )
    if new_topic is None:
        TRANSLATION_ROOM_PERSISTENCE_STATE = "topic_too_long"
        log.warning(
            "Translation room persistence marker skipped | channel=%s | reason=topic_limit",
            channel.id,
        )
        return False
    if new_topic == current_topic:
        TRANSLATION_ROOM_PERSISTENCE_STATE = "discord_channel_topic"
        return True
    if _discord_http_quarantined() or _discord_outbound_block_remaining() > 0:
        TRANSLATION_ROOM_PERSISTENCE_STATE = "discord_quarantined"
        log.warning(
            "Translation room persistence marker skipped during Discord quarantine/cooldown | channel=%s | no HTTP sent",
            channel.id,
        )
        return False
    try:
        await channel.edit(
            topic=new_topic or None,
            reason="JAVIS translation-room persistence marker",
        )
        TRANSLATION_ROOM_PERSISTENCE_STATE = "discord_channel_topic"
        log.info(
            "Translation room persistence marker updated | channel=%s | enabled=%s",
            channel.id,
            enabled,
        )
        return True
    except discord.HTTPException as exc:
        if getattr(exc, "status", None) == 429:
            try:
                _record_discord_outbound_429(exc, context="translation-room:persistence-marker")
            except Exception:
                pass
        TRANSLATION_ROOM_PERSISTENCE_STATE = "marker_update_failed"
        log.warning(
            "Translation room persistence marker update failed safely | channel=%s | status=%s | %r",
            channel.id,
            getattr(exc, "status", None),
            exc,
        )
        return False
    except discord.Forbidden:
        TRANSLATION_ROOM_PERSISTENCE_STATE = "bot_missing_manage_channels"
        log.warning(
            "Translation room persistence marker unavailable | channel=%s | bot needs Manage Channels to persist /setroom across deploys",
            channel.id,
        )
        return False
    except Exception as exc:
        TRANSLATION_ROOM_PERSISTENCE_STATE = "marker_update_failed"
        log.warning(
            "Translation room persistence marker update failed safely | channel=%s | %r",
            channel.id,
            exc,
        )
        return False


async def _recover_translation_rooms_from_discord() -> None:
    """Recover /setroom state from invisible channel-topic markers after redeploy."""
    global TRANSLATION_ROOM_PERSISTENCE_STATE
    recovered: dict[str, set[int]] = {}
    for guild in bot.guilds:
        for channel in guild.text_channels:
            if _topic_has_translation_room_marker(channel.topic):
                recovered.setdefault(str(guild.id), set()).add(channel.id)

    async with TRANSLATION_ROOMS_IO_LOCK:
        if recovered:
            for guild_id, channel_ids in recovered.items():
                TRANSLATION_ROOMS[guild_id] = set(channel_ids)
            await asyncio.to_thread(_save_translation_rooms_sync)
            TRANSLATION_ROOM_PERSISTENCE_STATE = "discord_channel_topic"
            log.info(
                "Translation rooms recovered from Discord channel topics | guilds=%d | rooms=%d",
                len(recovered),
                sum(len(v) for v in recovered.values()),
            )
        elif TRANSLATION_ROOMS:
            # Keep the local cache as a compatibility fallback. It is not persistent
            # across Render Free deploys, but it remains useful within the same process.
            TRANSLATION_ROOM_PERSISTENCE_STATE = "local_cache_only"
            log.info(
                "No Discord translation-room markers found | using local cache | rooms=%d",
                _translation_room_count(),
            )
        else:
            TRANSLATION_ROOM_PERSISTENCE_STATE = "empty"


_load_translation_rooms_sync()

SUPPORTED = {"en", "th", "ko"}
LANG_NAMES = {"en": "EN", "th": "TH", "ko": "KO"}


def load_dictionary() -> list[dict]:
    with DICTIONARY_PATH.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list):
        raise ValueError("dictionary.json must contain a JSON array")
    return data


TWOM_DICTIONARY = load_dictionary()


class Protector:
    """Protect URLs, mentions, custom emoji, and TWOM terms from translation."""

    def __init__(self):
        self.replacements: dict[str, str] = {}
        self.counter = 0

    def add(self, original: str, prefix: str = "JAVISX") -> str:
        token = f"{prefix}{self.counter}QZ"
        self.counter += 1
        self.replacements[token] = original
        return token

    def protect_regex(self, text: str, pattern: str, flags: int = 0) -> str:
        regex = re.compile(pattern, flags)

        def repl(match: re.Match) -> str:
            return self.add(match.group(0))

        return regex.sub(repl, text)

    def restore(self, text: str) -> str:
        for token, original in sorted(self.replacements.items(), key=lambda x: -len(x[0])):
            text = text.replace(token, original)
        return text


def detect_language(text: str) -> str:
    explicit = re.match(r"^\s*\[(EN|TH|KO)\]\s*", text, re.IGNORECASE)
    if explicit:
        return explicit.group(1).lower()

    thai = len(re.findall(r"[\u0E00-\u0E7F]", text))
    hangul = len(re.findall(r"[\uAC00-\uD7AF\u1100-\u11FF]", text))
    latin = len(re.findall(r"[A-Za-z]", text))

    if thai > 0 and thai >= max(hangul, latin // 2):
        return "th"
    if hangul > 0 and hangul >= max(thai, latin // 2):
        return "ko"
    return "en"


def strip_language_prefix(text: str) -> str:
    return re.sub(r"^\s*\[(EN|TH|KO)\]\s*", "", text, count=1, flags=re.IGNORECASE)


# URLs and emoji are non-translatable content.  Do NOT replace these
# fragments with placeholder tokens before translation: some SentencePiece /
# CTranslate2 tokenizers can alter placeholder text (e.g. JAVISX1QZ). Instead,
# v1.0.13 splits the message into translatable and non-translatable spans,
# translates only the language spans, and rejoins the untouched URLs/emoji.
# Keep sentence punctuation outside the protected URL span so the exact URL remains clickable.
URL_PATTERN = r"(?:https?://|www\.)[^\s<>]*[^\s.,;:!?<>\)\]\}]"
CUSTOM_DISCORD_EMOJI_PATTERN = r"<a?:[A-Za-z0-9_]+:\d+>"
MENTION_PATTERN = r"<@!?\d+>"
# Common Unicode emoji blocks plus variation selectors / ZWJ / skin tones.
UNICODE_EMOJI_PATTERN = (
    r"(?:[\U0001F1E6-\U0001F1FF]"
    r"|[\U0001F300-\U0001F5FF]"
    r"|[\U0001F600-\U0001F64F]"
    r"|[\U0001F680-\U0001F6FF]"
    r"|[\U0001F700-\U0001F77F]"
    r"|[\U0001F780-\U0001F7FF]"
    r"|[\U0001F800-\U0001F8FF]"
    r"|[\U0001F900-\U0001F9FF]"
    r"|[\U0001FA00-\U0001FAFF]"
    r"|[\u2300-\u23FF]"
    r"|[\u2600-\u27BF])"
    r"(?:[\uFE0E\uFE0F]|[\U0001F3FB-\U0001F3FF])?"
    r"(?:\u200D"
    r"(?:[\U0001F1E6-\U0001F1FF]|[\U0001F300-\U0001FAFF]|[\u2600-\u27BF])"
    r"(?:[\uFE0E\uFE0F]|[\U0001F3FB-\U0001F3FF])?)*"
    r"(?:[0-9#*]\uFE0F?\u20E3)?"
)
NON_TRANSLATABLE_RE = re.compile(
    rf"(?:{URL_PATTERN}|{MENTION_PATTERN}|{CUSTOM_DISCORD_EMOJI_PATTERN}|{UNICODE_EMOJI_PATTERN})",
    re.IGNORECASE,
)


def split_non_translatable_spans(text: str) -> list[tuple[bool, str]]:
    """Split text into (is_protected, fragment) spans without placeholder tokens."""
    spans: list[tuple[bool, str]] = []
    last = 0
    for match in NON_TRANSLATABLE_RE.finditer(text):
        if match.start() > last:
            spans.append((False, text[last:match.start()]))
        spans.append((True, match.group(0)))
        last = match.end()
    if last < len(text):
        spans.append((False, text[last:]))
    if not spans:
        spans.append((False, text))
    return spans


def has_translatable_text_after_removing_nontext(text: str) -> bool:
    """Return True when any normal language text remains."""
    remaining = NON_TRANSLATABLE_RE.sub("", text)
    # Remove common zero-width/variation characters left by emoji sequences.
    remaining = remaining.replace("\u200d", "").replace("\ufe0f", "").replace("\ufe0e", "")
    return bool(remaining.strip())


def protect_twom_terms(text: str, source_lang: str, protector: Protector) -> str:
    entries = []
    for item in TWOM_DICTIONARY:
        if not isinstance(item, dict):
            continue
        aliases = item.get(source_lang, [])
        if isinstance(aliases, str):
            aliases = [aliases]
        for alias in aliases:
            if isinstance(alias, str) and alias.strip():
                entries.append(alias.strip())

    entries.sort(key=len, reverse=True)
    for alias in entries:
        if re.search(r"[A-Za-z]", alias):
            pattern = rf"(?<![A-Za-z0-9_]){re.escape(alias)}(?![A-Za-z0-9_])"
            text = protector.protect_regex(text, pattern, re.IGNORECASE)
        elif alias in text:
            text = text.replace(alias, protector.add(alias))
    return text


def restore_twom_terms(text: str, protector: Protector, target_lang: str) -> str:
    for token, original in list(protector.replacements.items()):
        target = None
        original_lower = original.lower()
        for item in TWOM_DICTIONARY:
            if not isinstance(item, dict):
                continue
            all_aliases = []
            for code in SUPPORTED:
                vals = item.get(code, [])
                if isinstance(vals, str):
                    vals = [vals]
                all_aliases.extend(str(v).lower() for v in vals)
            if original_lower in all_aliases:
                value = item.get(target_lang)
                if isinstance(value, str):
                    target = value
                break
        text = text.replace(token, target if target is not None else original)
    return text


def protect_common_content(text: str, protector: Protector) -> str:
    """Defensively protect common Discord/non-translatable content.

    The message is normally split by split_non_translatable_spans() before
    this function runs, so URL/emoji-only spans never reach the translator.
    This function is kept as a defensive second layer for any content that
    remains inside a translatable fragment.
    """
    text = protector.protect_regex(text, URL_PATTERN, re.IGNORECASE)
    text = protector.protect_regex(text, MENTION_PATTERN)
    text = protector.protect_regex(text, CUSTOM_DISCORD_EMOJI_PATTERN)
    text = protector.protect_regex(text, UNICODE_EMOJI_PATTERN)
    return text


def prepare_for_translation(text: str, source_lang: str) -> tuple[str, Protector]:
    """Prepare only ordinary text for the model.

    TWOM terms are intentionally NOT replaced with placeholder tokens here.
    In v1.0.16 those placeholders were sent through SentencePiece/CTranslate2,
    which can make the model copy/drop the source term and produce mixed-language
    output. TWOM terms are now handled as explicit glossary spans in
    split_translation_spans() before the model is called.
    """
    protector = Protector()
    prepared = protect_common_content(text, protector)
    return prepared, protector


def _twom_glossary_for(source_lang: str, target_lang: str) -> list[tuple[str, str]]:
    """Return source aliases and their target-language replacements.

    Matching is source-language aware and longest-first. Empty/missing target
    values are ignored so an incomplete dictionary entry never removes text.
    """
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in TWOM_DICTIONARY:
        if not isinstance(item, dict):
            continue
        aliases = item.get(source_lang, [])
        if isinstance(aliases, str):
            aliases = [aliases]
        target_value = item.get(target_lang)
        if isinstance(target_value, str):
            target = target_value.strip()
        elif isinstance(target_value, list):
            target = next((str(v).strip() for v in target_value if isinstance(v, str) and v.strip()), "")
        else:
            target = ""
        if not target:
            continue
        for alias in aliases:
            if not isinstance(alias, str):
                continue
            alias = alias.strip()
            if not alias:
                continue
            key = alias.casefold() if re.search(r"[A-Za-z]", alias) else alias
            if key in seen:
                continue
            seen.add(key)
            pairs.append((alias, target))
    pairs.sort(key=lambda item: len(item[0]), reverse=True)
    return pairs


def split_translation_spans(
    text: str, source_lang: str, target_lang: str
) -> list[tuple[str, str, str | None]]:
    """Split text into model text, non-translatable text, and TWOM glossary spans.

    URLs/mentions/emoji remain byte-for-byte unchanged. TWOM terms are replaced
    directly with their target-language glossary value instead of placeholder
    tokens, so the translation model never receives artificial JAVISX... tokens.
    """
    glossary = _twom_glossary_for(source_lang, target_lang)
    if not glossary:
        return [("translate", frag, None) if not protected else ("protected", frag, None)
                for protected, frag in split_non_translatable_spans(text)]

    latin_patterns: list[str] = []
    plain_patterns: list[str] = []
    target_by_alias: dict[str, str] = {}
    for alias, target in glossary:
        key = alias.casefold() if re.search(r"[A-Za-z]", alias) else alias
        target_by_alias[key] = target
        if re.search(r"[A-Za-z]", alias):
            latin_patterns.append(
                rf"(?<![A-Za-z0-9_]){re.escape(alias)}(?![A-Za-z0-9_])"
            )
        else:
            plain_patterns.append(re.escape(alias))

    alternatives = latin_patterns + plain_patterns
    if not alternatives:
        return [("translate", frag, None) if not protected else ("protected", frag, None)
                for protected, frag in split_non_translatable_spans(text)]

    glossary_re = re.compile("|".join(alternatives), re.IGNORECASE)
    result: list[tuple[str, str, str | None]] = []

    for protected, fragment in split_non_translatable_spans(text):
        if protected or not fragment:
            result.append(("protected", fragment, None))
            continue

        last = 0
        for match in glossary_re.finditer(fragment):
            if match.start() > last:
                result.append(("translate", fragment[last:match.start()], None))
            alias = match.group(0)
            key = alias.casefold() if re.search(r"[A-Za-z]", alias) else alias
            target = target_by_alias.get(key)
            if target is not None:
                result.append(("twom", alias, target))
            else:
                result.append(("translate", alias, None))
            last = match.end()
        if last < len(fragment):
            result.append(("translate", fragment[last:], None))

    return result or [("translate", text, None)]


# ---------------------------------------------------------------------------
# Dedicated Argos translation subprocess
# ---------------------------------------------------------------------------

# The subprocess is intentionally tiny: it imports Argos only for one target
# translation, returns the result, then exits. This avoids keeping CTranslate2
# allocations alive between TH->EN / EN->KO (or the reverse pivot route).
ARGOS_SUBPROCESS_SCRIPT = r"""
import json
import os
import sys
import traceback
from pathlib import Path


def _package_roots():
    roots = []
    env_root = os.getenv("ARGOS_PACKAGES_DIR", "").strip()
    if env_root:
        roots.append(Path(env_root))
    home = Path.home()
    roots.extend([
        home / ".local" / "share" / "argos-translate" / "packages",
        Path("/root/.local/share/argos-translate/packages"),
        Path("/app/.local/share/argos-translate/packages"),
        Path("/usr/local/share/argos-translate/packages"),
    ])
    seen = set()
    out = []
    for root in roots:
        try:
            key = str(root.resolve())
        except Exception:
            key = str(root)
        if key and key not in seen:
            seen.add(key)
            out.append(root)
    return out


def _find_package(source_code, target_code):
    wanted = (source_code, target_code)
    for root in _package_roots():
        if not root.exists():
            continue
        try:
            metadata_files = list(root.glob("*/metadata.json"))
        except Exception:
            metadata_files = []
        for meta_path in metadata_files:
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if meta.get("type", "translate") != "translate":
                continue
            if (meta.get("from_code"), meta.get("to_code")) == wanted:
                return meta_path.parent, meta
    return None, None


def _translate_direct(package_dir, metadata, texts):
    # This follows the important decoding behavior used by Argos Translate's
    # PackageTranslation while keeping the subprocess lightweight: package
    # tokenizer + optional target_prefix + replace_unknowns + token batching +
    # length_penalty=0.2 are preserved, but the full Argos registry/SBD stack is
    # not imported into the worker. See Argos PackageTranslation source.
    import ctranslate2
    import sentencepiece as spm

    model_dir = package_dir / "model"
    sp_model = package_dir / "sentencepiece.model"
    if not model_dir.is_dir():
        raise RuntimeError(f"Argos model directory not found: {model_dir}")
    if not sp_model.exists():
        raise RuntimeError(
            "This JAVIS runtime expects Argos SentencePiece packages; "
            f"no sentencepiece.model found in {package_dir}"
        )

    tokenizer = spm.SentencePieceProcessor(model_file=str(sp_model))
    tokenized = [tokenizer.encode(text, out_type=str) for text in texts]
    if not tokenized:
        return []

    compute_type = os.getenv("ARGOS_COMPUTE_TYPE", "int8")
    device = os.getenv("ARGOS_DEVICE_TYPE", "cpu")
    try:
        inter_threads = max(1, int(os.getenv("ARGOS_INTER_THREADS", "1")))
    except ValueError:
        inter_threads = 1
    try:
        intra_threads = max(1, int(os.getenv("ARGOS_INTRA_THREADS", "1")))
    except ValueError:
        intra_threads = 1
    try:
        batch_size = max(1, int(os.getenv("ARGOS_BATCH_SIZE", "1")))
    except ValueError:
        batch_size = 1
    try:
        beam_size = max(1, int(os.getenv("ARGOS_BEAM_SIZE", "2")))
    except ValueError:
        beam_size = 2

    params = {
        "model_path": str(model_dir),
        "device": device,
        "inter_threads": inter_threads,
        "intra_threads": intra_threads,
    }
    if compute_type and compute_type != "auto":
        params["compute_type"] = compute_type

    translator = ctranslate2.Translator(**params)
    try:
        target_prefix = None
        prefix = str(metadata.get("target_prefix", "") or "")
        if prefix:
            # Argos passes target_prefix as the raw target vocabulary token.
            # Do not SentencePiece-encode it; that changes the prefix semantics.
            target_prefix = [[prefix]] * len(tokenized)

        results = translator.translate_batch(
            tokenized,
            target_prefix=target_prefix,
            replace_unknowns=True,
            max_batch_size=batch_size,
            batch_type="tokens",
            beam_size=beam_size,
            num_hypotheses=1,
            length_penalty=0.2,
            return_scores=False,
        )
        if len(results) != len(tokenized):
            raise RuntimeError(
                f"CTranslate2 returned {len(results)} results for {len(tokenized)} inputs"
            )

        output = []
        for result in results:
            if not result.hypotheses:
                raise RuntimeError("CTranslate2 returned no hypothesis")
            # Match Argos Translate's current SentencePiece detokenization path.
            # Using SentencePiece.decode() here can leave literal U+2581 markers
            # in the Discord output; Argos uses decode_pieces() instead.
            value = tokenizer.decode_pieces(result.hypotheses[0])
            value = value.replace("▁", " ")
            if prefix and value.startswith(prefix):
                value = value[len(prefix):]
            if value.startswith(" "):
                value = value[1:]
            output.append(value.strip())
        return output
    finally:
        del translator
        del tokenizer


def main():
    payload = json.loads(sys.stdin.read())
    source_lang = payload["source"]
    target_lang = payload["target"]
    texts = payload.get("texts")
    if texts is None:
        # Backward-compatible single-text payload.
        texts = [payload.get("text", "")]
    if not isinstance(texts, list):
        raise ValueError("texts must be a list")
    texts = [str(x) for x in texts]

    try:
        package_dir, metadata = _find_package(source_lang, target_lang)
        if package_dir is None:
            raise RuntimeError(
                f"Installed Argos model package not found: {source_lang}->{target_lang}"
            )
        result = _translate_direct(package_dir, metadata, texts)
        print(
            json.dumps(
                {
                    "ok": True,
                    "results": result,
                    "runner": "ct2-direct-argos-compatible-v1.0.20",
                    "source": source_lang,
                    "target": target_lang,
                },
                ensure_ascii=False,
            )
        )
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        print(json.dumps({"ok": False, "error": repr(exc)}, ensure_ascii=False))
        raise


if __name__ == "__main__":
    main()
"""


class ArgosWorkerClient:
    """One-shot CTranslate2 subprocess per target route.

    A route can contain multiple translatable spans, but they are sent in a
    single subprocess invocation so the model is loaded once per target. This
    reduces latency while preserving the memory behavior that motivated the
    isolated runner.
    """

    def __init__(self) -> None:
        self.started = False

    def start(self) -> None:
        self.started = True
        log.info(
            "Argos isolated runner ready | mode=subprocess-per-target | "
            "compute=%s | device=%s | batch=%s | beam=%s",
            os.getenv("ARGOS_COMPUTE_TYPE", "int8"),
            os.getenv("ARGOS_DEVICE_TYPE", "cpu"),
            os.getenv("ARGOS_BATCH_SIZE", "1"),
            os.getenv("ARGOS_BEAM_SIZE", "2"),
        )

    def ensure_alive(self) -> None:
        if not self.started:
            raise RuntimeError("Argos isolated runner is not started")

    def translate_many(self, texts: list[str], source_lang: str, target_lang: str) -> list[str]:
        self.ensure_alive()
        if not texts:
            return []

        started_at = time.monotonic()

        payload = json.dumps(
            {"texts": texts, "source": source_lang, "target": target_lang},
            ensure_ascii=False,
        )
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"

        log.info(
            "Argos target start | %s->%s | fragments=%d | chars=%d | batch=%s | compute=%s",
            source_lang,
            target_lang,
            len(texts),
            sum(len(x) for x in texts),
            env.get("ARGOS_BATCH_SIZE", "1"),
            env.get("ARGOS_COMPUTE_TYPE", "int8"),
        )

        try:
            completed = subprocess.run(
                [sys.executable, "-c", ARGOS_SUBPROCESS_SCRIPT],
                input=payload,
                text=True,
                capture_output=True,
                env=env,
                timeout=TRANSLATION_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(
                f"Argos target timed out after {TRANSLATION_TIMEOUT_SECONDS}s "
                f"({source_lang}->{target_lang})"
            ) from exc

        stderr = (completed.stderr or "").strip()
        stdout = (completed.stdout or "").strip()
        if stderr:
            for line in stderr.splitlines()[-40:]:
                logging.getLogger("JAVIS.argos-worker").info(line)

        response = None
        for line in reversed(stdout.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                candidate = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(candidate, dict) and "ok" in candidate:
                response = candidate
                break

        if completed.returncode != 0:
            error_detail = response.get("error") if isinstance(response, dict) else None
            if not error_detail:
                error_detail = stderr[-4000:] or "unknown Argos subprocess error"
            raise RuntimeError(
                f"Argos subprocess failed ({source_lang}->{target_lang}): {error_detail}"
            )

        if not isinstance(response, dict) or not response.get("ok"):
            raise RuntimeError(
                f"Argos subprocess returned no successful result ({source_lang}->{target_lang})"
            )

        results = response.get("results")
        if not isinstance(results, list) or len(results) != len(texts):
            raise RuntimeError(
                f"Argos subprocess returned {len(results) if isinstance(results, list) else 0} "
                f"results for {len(texts)} fragments ({source_lang}->{target_lang})"
            )

        results = [str(x) for x in results]
        elapsed_ms = int((time.monotonic() - started_at) * 1000)
        log.info(
            "Argos target complete | %s->%s | result_chars=%d | elapsed_ms=%d | subprocess_exit=%s",
            source_lang,
            target_lang,
            sum(len(x) for x in results),
            elapsed_ms,
            completed.returncode,
        )
        return results

    def translate(self, text: str, source_lang: str, target_lang: str) -> str:
        return self.translate_many([text], source_lang, target_lang)[0]

    def shutdown(self) -> None:
        self.started = False


ARGOS_WORKER: ArgosWorkerClient | None = None

# Discord startup state. A Discord HTTP 429 must not crash the Render process.
# Once a 429 is observed, the current process enters a hard quarantine: it records
# Retry-After/telemetry and makes no further Discord HTTP request attempts.
DISCORD_LOGIN_STATE = "starting"
DISCORD_LOGIN_RETRY_COUNT = 0
DISCORD_LOGIN_RETRY_AFTER = 0.0
DISCORD_LOGIN_SESSION_RECOVERY_COUNT = 0
DISCORD_LOGIN_HTTP_REBUILD_COUNT = 0
DISCORD_QUARANTINED = False
DISCORD_QUARANTINE_CONTEXT = ""
DISCORD_QUARANTINE_RETRY_AFTER = 0.0
DISCORD_QUARANTINE_CF_RAY = ""
DISCORD_QUARANTINE_UNBLOCK_AT_UTC = "-"

# Render zero-downtime deploys start a new instance before SIGTERM-ing the old one.
# Delay only the FIRST Discord login attempt so the old Gateway has time to hand over.
# This does not probe Discord during an existing restriction; the 429 Retry-After
# value remains the authoritative retry timer.
DISCORD_STARTUP_HANDOVER_DELAY_SECONDS = max(
    0.0,
    float(os.getenv("DISCORD_STARTUP_HANDOVER_DELAY", "75")),
)
DISCORD_SHUTDOWN_EVENT = asyncio.Event()
DISCORD_SHUTDOWN_REQUESTED = False
DISCORD_LOGIN_LAST_STATUS = 0
DISCORD_LOGIN_LAST_SCOPE = ""
DISCORD_LOGIN_LAST_GLOBAL = False
DISCORD_LOGIN_LAST_RETRY_AFTER = 0.0
DISCORD_LOGIN_LAST_CF_RAY = ""
DISCORD_LOGIN_LAST_VIA = ""
DISCORD_LOGIN_LAST_SERVER = ""
DISCORD_LOGIN_LAST_MESSAGE = ""

# Central outbound Discord HTTP quarantine/cooldown. Any Discord REST 429 arms
# the process-local gate using Retry-After and permanently blocks further Discord
# HTTP attempts for this process, so the same blocked source is never retried.
DISCORD_OUTBOUND_BLOCKED_UNTIL_MONO = 0.0
DISCORD_OUTBOUND_BLOCKED_UNTIL_UTC = "-"
DISCORD_OUTBOUND_LAST_429_RETRY_AFTER = 0.0
DISCORD_OUTBOUND_LAST_429_CONTEXT = ""
DISCORD_OUTBOUND_LAST_CF_RAY = ""

# Discord request telemetry / Render egress identity.
# Diagnostic metadata only; this does not change Discord request behavior.
DISCORD_HTTP_ATTEMPT = 0
DISCORD_INVALID_REQUEST_COUNT = 0
DISCORD_LAST_REQUEST_STATUS_CODE: int | str = "-"
DISCORD_LAST_REQUEST_429_SCOPE = "-"
DISCORD_LAST_REQUEST_RETRY_AFTER = 0.0
DISCORD_LAST_REQUEST_CF_RAY = "-"
DISCORD_LAST_REQUEST_CONTEXT = "-"
DISCORD_LAST_REQUEST_ROUTE = "-"
DISCORD_REQUEST_CONTEXT = contextvars.ContextVar("javis_discord_request_context", default="")

RENDER_SERVICE = (os.getenv("RENDER_SERVICE", "").strip() or os.getenv("RENDER_SERVICE_NAME", "").strip() or os.getenv("RENDER_SERVICE_ID", "").strip())
if not RENDER_SERVICE:
    external_hostname = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip()
    RENDER_SERVICE = external_hostname.split(".", 1)[0] if external_hostname else "-"
RENDER_REGION = os.getenv("RENDER_REGION", "").strip() or os.getenv("RENDER_SERVICE_REGION", "").strip() or "-"
OUTBOUND_IP = os.getenv("OUTBOUND_IP_OVERRIDE", "").strip() or "-"
OUTBOUND_IP_LAST_CHECK_AT = 0.0
OUTBOUND_IP_LAST_ERROR = ""
OUTBOUND_IP_REFRESH_INTERVAL_SECONDS = max(900.0, float(os.getenv("OUTBOUND_IP_REFRESH_INTERVAL", "1800")))
OUTBOUND_IP_REFRESH_TASK: asyncio.Task | None = None


def _preserve_whitespace(fragment: str) -> tuple[str, str, str]:
    left = fragment[: len(fragment) - len(fragment.lstrip())]
    right = fragment[len(fragment.rstrip()):]
    core = fragment.strip()
    return left, core, right


def translate_sync(text: str, source_lang: str, target_lang: str) -> str:
    if ARGOS_WORKER is None:
        raise RuntimeError("Argos isolated runner is not started")

    spans = split_translation_spans(text, source_lang, target_lang)
    output: list[str] = []
    jobs: list[tuple[int, Protector, str, str, str]] = []
    glossary_count = 0

    for kind, fragment, glossary_target in spans:
        if kind == "protected":
            output.append(fragment)
            continue
        if kind == "twom":
            # Direct glossary replacement: the model never sees an artificial
            # placeholder, so it cannot leak the source-language term.
            output.append(glossary_target if glossary_target is not None else fragment)
            glossary_count += 1
            continue

        left, core, right = _preserve_whitespace(fragment)
        if not core:
            output.append(fragment)
            continue
        prepared, protector = prepare_for_translation(core, source_lang)
        output_index = len(output)
        output.append(None)  # type: ignore[arg-type]
        jobs.append((output_index, protector, left, right, prepared))

    if jobs:
        results = ARGOS_WORKER.translate_many(
            [job[4] for job in jobs], source_lang, target_lang
        )
        for job, result in zip(jobs, results):
            idx, protector, left, right, _prepared = job
            restored = protector.restore(result)
            output[idx] = left + restored + right

    combined = "".join(output)
    log.info(
        "Preserved non-translatable spans | source=%s | target=%s | protected_spans=%d | glossary_spans=%d | translated_spans=%d",
        source_lang,
        target_lang,
        sum(1 for kind, _, _ in spans if kind == "protected"),
        glossary_count,
        len(jobs),
    )
    return combined


def translate_all_sync(original: str) -> dict[str, str]:
    source_lang = detect_language(original)
    clean = strip_language_prefix(original).strip()

    if not clean:
        return {"source": source_lang, "en": "", "th": "", "ko": "", "errors": {}}

    log.info("Translating message | source=%s | chars=%d", source_lang, len(clean))
    targets: dict[str, str] = {}
    errors: dict[str, str] = {}

    def run_target(label: str, source: str, target: str, text: str) -> str | None:
        try:
            value = translate_sync(text, source, target)
            if not value.strip():
                raise RuntimeError(f"Empty translation result: {source}->{target}")
            targets[label] = value
            return value
        except Exception as exc:
            errors[f"{source}->{target}"] = str(exc)
            log.exception("Target translation failed | %s->%s", source, target)
            return None

    if source_lang == "en":
        run_target("th", "en", "th", clean)
        run_target("ko", "en", "ko", clean)
    elif source_lang == "th":
        # Correct pivot behavior: Thai -> English first, then English -> Korean
        # using the English result. v1.0.14 incorrectly sent raw Thai text into
        # the English->Korean model, which explains poor/empty Korean output.
        english = run_target("en", "th", "en", clean)
        if english:
            run_target("ko", "en", "ko", english)
    else:
        # Correct pivot behavior: Korean -> English first, then English -> Thai
        # using the English result.
        english = run_target("en", "ko", "en", clean)
        if english:
            run_target("th", "en", "th", english)

    return {"source": source_lang, **targets, "errors": errors}


def build_response(result: dict[str, str]) -> str:
    source = result["source"]
    errors = result.get("errors", {})
    lines = []

    if source == "th":
        if result.get("en"):
            lines.append(f"[EN] {result['en']}")
        if result.get("ko"):
            lines.append(f"[KO] {result['ko']}")
    elif source == "en":
        if result.get("th"):
            lines.append(f"[TH] {result['th']}")
        if result.get("ko"):
            lines.append(f"[KO] {result['ko']}")
    else:
        if result.get("en"):
            lines.append(f"[EN] {result['en']}")
        if result.get("th"):
            lines.append(f"[TH] {result['th']}")

    if errors and lines:
        log.warning("Partial translation response | errors=%s", errors)
    if not lines:
        raise RuntimeError(
            "No translation target completed successfully: "
            + (json.dumps(errors, ensure_ascii=False) if errors else "unknown error")
        )
    return "\n".join(lines)


async def index(request: web.Request) -> web.Response:
    return web.FileResponse(INDEX_PATH)


async def health(request: web.Request) -> web.Response:
    token_configured = bool(get_discord_token())
    worker_alive = ARGOS_WORKER is not None and ARGOS_WORKER.started
    return web.json_response(
        {
            # The HTTP service + translation worker are alive even while Discord
            # temporarily rate-limits the login request. Keep this 200 so a
            # Render health check does not turn a transient 429 into a restart loop.
            "ok": token_configured and worker_alive,
            "bot": "JAVIS",
            "version": JAVIS_VERSION,
            "engine": "Argos Translate + CTranslate2",
            "compute_type": os.getenv("ARGOS_COMPUTE_TYPE", "auto"),
            "device_type": os.getenv("ARGOS_DEVICE_TYPE", "cpu"),
            "chunk_type": os.getenv("ARGOS_CHUNK_TYPE", "MINISBD"),
            "batch_size": int(os.getenv("ARGOS_BATCH_SIZE", "1")),
            "beam_size": int(os.getenv("ARGOS_BEAM_SIZE", "2")),
            "korean_engine": os.getenv("ARGOS_KO_ENGINE", "argos-native"),
            "korean_beam_size": int(os.getenv("ARGOS_KO_BEAM_SIZE", "4")),
            "translation_worker_alive": worker_alive,
            "translation_room_persistence_state": TRANSLATION_ROOM_PERSISTENCE_STATE,
            "translation_runner_mode": "ct2-direct-argos-compatible-v1.0.20-per-target",
            "discord_session_recovery_mode": "fresh-httpclient-object-after-login-transport-failure",
            "quality_mode": "argos-compatible-decode-pieces+raw-target-prefix+pivot-fix+twom-span-glossary",
            "decode_mode": "SentencePiece.decode_pieces + U+2581 normalization + no-TWOM-placeholders",
            "pivot_mode": "th->en->ko and ko->en->th",
            "non_translatable_mode": "segment-preserve",
            "response_mode": "progressive-first-result-then-edit",
            "argos_packages_dir": os.getenv("ARGOS_PACKAGES_DIR", ""),
            "discord_token_configured": token_configured,
            "discord_ready": bot.is_ready(),
            "discord_login_state": DISCORD_LOGIN_STATE,
            "discord_login_retry_count": DISCORD_LOGIN_RETRY_COUNT,
            "discord_login_retry_after": DISCORD_LOGIN_RETRY_AFTER,
            "discord_login_session_recovery_count": DISCORD_LOGIN_SESSION_RECOVERY_COUNT,
            "discord_login_http_rebuild_count": DISCORD_LOGIN_HTTP_REBUILD_COUNT,
            "discord_quarantined": DISCORD_QUARANTINED,
            "discord_quarantine_context": DISCORD_QUARANTINE_CONTEXT,
            "discord_quarantine_retry_after": DISCORD_QUARANTINE_RETRY_AFTER,
            "discord_quarantine_cf_ray": DISCORD_QUARANTINE_CF_RAY,
            "discord_quarantine_unblock_at_utc": DISCORD_QUARANTINE_UNBLOCK_AT_UTC,
            "discord_startup_handover_delay_seconds": DISCORD_STARTUP_HANDOVER_DELAY_SECONDS,
            "discord_shutdown_requested": DISCORD_SHUTDOWN_REQUESTED,
            "discord_login_last_status": DISCORD_LOGIN_LAST_STATUS,
            "discord_login_last_scope": DISCORD_LOGIN_LAST_SCOPE,
            "discord_login_last_global": DISCORD_LOGIN_LAST_GLOBAL,
            "discord_login_last_retry_after": DISCORD_LOGIN_LAST_RETRY_AFTER,
            "discord_login_last_cf_ray": DISCORD_LOGIN_LAST_CF_RAY,
            "discord_login_last_via": DISCORD_LOGIN_LAST_VIA,
            "discord_login_last_server": DISCORD_LOGIN_LAST_SERVER,
            "discord_login_last_message": DISCORD_LOGIN_LAST_MESSAGE,
            "discord_outbound_block_retry_after": max(0.0, DISCORD_OUTBOUND_BLOCKED_UNTIL_MONO - time.monotonic()),
            "discord_outbound_last_429_retry_after": DISCORD_OUTBOUND_LAST_429_RETRY_AFTER,
            "discord_outbound_last_429_context": DISCORD_OUTBOUND_LAST_429_CONTEXT,
            "discord_outbound_last_429_cf_ray": DISCORD_OUTBOUND_LAST_CF_RAY,
            "discord_outbound_blocked_until_utc": DISCORD_OUTBOUND_BLOCKED_UNTIL_UTC,
            "render_service": RENDER_SERVICE,
            "render_region": RENDER_REGION,
            "outbound_ip": OUTBOUND_IP,
            "outbound_ip_last_check_at": OUTBOUND_IP_LAST_CHECK_AT,
            "outbound_ip_last_error": OUTBOUND_IP_LAST_ERROR,
            "discord_http_attempt": DISCORD_HTTP_ATTEMPT,
            "discord_invalid_request_count": DISCORD_INVALID_REQUEST_COUNT,
            "discord_last_request_status_code": DISCORD_LAST_REQUEST_STATUS_CODE,
            "discord_last_request_429_scope": DISCORD_LAST_REQUEST_429_SCOPE,
            "discord_last_request_retry_after": DISCORD_LAST_REQUEST_RETRY_AFTER,
            "discord_last_request_cf_ray": DISCORD_LAST_REQUEST_CF_RAY,
            "discord_last_request_context": DISCORD_LAST_REQUEST_CONTEXT,
            "discord_last_request_route": DISCORD_LAST_REQUEST_ROUTE,
            "discord_request_telemetry": {
                "BOT_NAME": (os.getenv("BOT_NAME", "JARVIS").strip() or "JARVIS"),
                "BOT_USER_ID": str(getattr(getattr(bot, "user", None), "id", "") or "-"),
                "APPLICATION_ID": str(getattr(bot, "application_id", None) or os.getenv("DISCORD_APPLICATION_ID", "-") or "-"),
                "RENDER_SERVICE": RENDER_SERVICE,
                "RENDER_REGION": RENDER_REGION,
                "OUTBOUND_IP": OUTBOUND_IP,
                "DISCORD_HTTP_ATTEMPT": DISCORD_HTTP_ATTEMPT,
                "STATUS_CODE": DISCORD_LAST_REQUEST_STATUS_CODE,
                "429_SCOPE": DISCORD_LAST_REQUEST_429_SCOPE,
                "RETRY_AFTER": DISCORD_LAST_REQUEST_RETRY_AFTER,
                "CF-RAY": DISCORD_LAST_REQUEST_CF_RAY,
                "INVALID_REQUEST_COUNT": DISCORD_INVALID_REQUEST_COUNT,
                "REQUEST_CONTEXT": DISCORD_LAST_REQUEST_CONTEXT,
            },
        },
        status=200 if token_configured and worker_alive else 503,
    )


async def start_http_server() -> web.AppRunner:
    app = web.Application()
    app.add_routes([
        web.get("/", index),
        web.get("/health", health),
        web.get("/ping", health),
    ])
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info("Health server listening on port %s", PORT)
    return runner


def _safe_bot_name() -> str:
    user = getattr(bot, "user", None)
    return str(getattr(user, "name", "") or os.getenv("BOT_NAME", "JARVIS") or "JARVIS")


def _safe_bot_user_id() -> str:
    user = getattr(bot, "user", None)
    return str(getattr(user, "id", "") or "-")


def _safe_application_id() -> str:
    application_id = getattr(bot, "application_id", None)
    if application_id:
        return str(application_id)
    return os.getenv("DISCORD_APPLICATION_ID", "").strip() or "-"


def _sanitize_discord_route(route: object) -> str:
    method = str(getattr(route, "method", "?") or "?")
    path = str(getattr(route, "path", "") or "")
    if not path:
        path = str(getattr(route, "url", "") or route)
    path = re.sub(r"(/webhooks/[^/]+/)[^/?]+", r"\1[redacted]", path)
    path = re.sub(r"(/interactions/[^/]+/)[^/?]+", r"\1[redacted]", path)
    return f"{method} {path}"[:500]


def _extract_discord_error_metadata(exc: Exception) -> tuple[int | str, str, float, str]:
    status = getattr(exc, "status", None)
    try:
        status_value: int | str = int(status) if status is not None else "-"
    except (TypeError, ValueError):
        status_value = str(status or "-")
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) or {}
    scope = "-"
    if status_value == 429:
        try:
            scope = str(headers.get("X-RateLimit-Scope") or headers.get("x-ratelimit-scope") or "unknown")
        except Exception:
            scope = "-"
    retry_after = 0.0
    try:
        retry_after = float(getattr(exc, "retry_after", 0) or 0)
    except (TypeError, ValueError):
        retry_after = 0.0
    if retry_after <= 0:
        for key in ("Retry-After", "retry-after", "X-RateLimit-Reset-After", "x-ratelimit-reset-after"):
            try:
                raw = headers.get(key)
            except Exception:
                raw = None
            if raw is None:
                continue
            try:
                retry_after = max(0.0, float(raw))
                break
            except (TypeError, ValueError):
                continue
    try:
        cf_ray = str(headers.get("CF-Ray") or headers.get("cf-ray") or "-")
    except Exception:
        cf_ray = "-"
    return status_value, scope, retry_after, cf_ray


def _record_discord_request_telemetry(*, status_code: int | str, scope: str = "-", retry_after: float = 0.0, cf_ray: str = "-", context: str = "-", route: str = "-") -> None:
    global DISCORD_INVALID_REQUEST_COUNT
    global DISCORD_LAST_REQUEST_STATUS_CODE, DISCORD_LAST_REQUEST_429_SCOPE
    global DISCORD_LAST_REQUEST_RETRY_AFTER, DISCORD_LAST_REQUEST_CF_RAY
    global DISCORD_LAST_REQUEST_CONTEXT, DISCORD_LAST_REQUEST_ROUTE

    normalized_scope = str(scope or "-")
    if status_code in {401, 403, 429} and not (status_code == 429 and normalized_scope == "shared"):
        DISCORD_INVALID_REQUEST_COUNT += 1

    DISCORD_LAST_REQUEST_STATUS_CODE = status_code
    DISCORD_LAST_REQUEST_429_SCOPE = normalized_scope if status_code == 429 else "-"
    DISCORD_LAST_REQUEST_RETRY_AFTER = max(0.0, float(retry_after or 0.0))
    DISCORD_LAST_REQUEST_CF_RAY = str(cf_ray or "-")
    DISCORD_LAST_REQUEST_CONTEXT = str(context or "-")[:500]
    DISCORD_LAST_REQUEST_ROUTE = str(route or "-")[:500]

    log.info(
        "Discord request telemetry | BOT_NAME=%s | BOT_USER_ID=%s | APPLICATION_ID=%s | RENDER_SERVICE=%s | RENDER_REGION=%s | OUTBOUND_IP=%s | DISCORD_HTTP_ATTEMPT=%d | STATUS_CODE=%s | 429_SCOPE=%s | RETRY_AFTER=%.3f | CF-RAY=%s | INVALID_REQUEST_COUNT=%d | REQUEST_CONTEXT=%s | ROUTE=%s",
        _safe_bot_name(), _safe_bot_user_id(), _safe_application_id(), RENDER_SERVICE, RENDER_REGION,
        OUTBOUND_IP, DISCORD_HTTP_ATTEMPT, status_code, normalized_scope, max(0.0, float(retry_after or 0.0)),
        cf_ray or "-", DISCORD_INVALID_REQUEST_COUNT, str(context or "-")[:500], str(route or "-")[:500],
    )


async def _telemetry_wrapped_discord_http_request(original_request, route, *args, **kwargs):
    global DISCORD_HTTP_ATTEMPT
    DISCORD_HTTP_ATTEMPT += 1
    route_text = _sanitize_discord_route(route)
    context = DISCORD_REQUEST_CONTEXT.get() or f"discord-api:{route_text}"
    try:
        result = await original_request(route, *args, **kwargs)
        _record_discord_request_telemetry(status_code="2xx", context=context, route=route_text)
        return result
    except discord.HTTPException as exc:
        status_code, scope, retry_after, cf_ray = _extract_discord_error_metadata(exc)
        _record_discord_request_telemetry(status_code=status_code, scope=scope, retry_after=retry_after, cf_ray=cf_ray, context=context, route=route_text)
        raise
    except Exception:
        _record_discord_request_telemetry(status_code="transport-error", context=context, route=route_text)
        raise


def _install_discord_http_telemetry() -> None:
    http_client = getattr(bot, "http", None)
    if http_client is None or getattr(http_client, "_javis_telemetry_wrapped", False):
        return
    original_request = http_client.request

    async def _wrapped(self, route, *args, **kwargs):
        return await _telemetry_wrapped_discord_http_request(original_request, route, *args, **kwargs)

    http_client.request = MethodType(_wrapped, http_client)
    http_client._javis_telemetry_wrapped = True
    http_client._javis_telemetry_original_request = original_request
    log.info("Discord HTTP telemetry installed | client=%s", type(http_client).__name__)


async def _refresh_outbound_ip() -> None:
    global OUTBOUND_IP, OUTBOUND_IP_LAST_CHECK_AT, OUTBOUND_IP_LAST_ERROR
    override = os.getenv("OUTBOUND_IP_OVERRIDE", "").strip()
    if override:
        OUTBOUND_IP = override
        OUTBOUND_IP_LAST_CHECK_AT = time.time()
        OUTBOUND_IP_LAST_ERROR = ""
        log.info("Render outbound IP override configured | OUTBOUND_IP=%s", OUTBOUND_IP)
        return

    timeout = aiohttp.ClientTimeout(total=8)
    providers = ("https://api.ipify.org?format=json", "https://ifconfig.me/ip")
    last_error = ""
    for url in providers:
        try:
            async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": "JAVIS/1.0.27"}) as session:
                async with session.get(url) as response:
                    if response.status != 200:
                        last_error = f"{url} -> HTTP {response.status}"
                        continue
                    if "ipify" in url:
                        data = await response.json(content_type=None)
                        ip_value = str(data.get("ip") or "").strip() if isinstance(data, dict) else ""
                    else:
                        ip_value = (await response.text()).strip()
                    if ip_value and len(ip_value) <= 64:
                        OUTBOUND_IP = ip_value
                        OUTBOUND_IP_LAST_CHECK_AT = time.time()
                        OUTBOUND_IP_LAST_ERROR = ""
                        log.info("Render outbound IP detected | OUTBOUND_IP=%s | provider=%s | RENDER_SERVICE=%s | RENDER_REGION=%s", OUTBOUND_IP, url, RENDER_SERVICE, RENDER_REGION)
                        return
                    last_error = f"{url} -> empty IP response"
        except Exception as exc:
            last_error = f"{url} -> {type(exc).__name__}: {exc}"
    OUTBOUND_IP_LAST_CHECK_AT = time.time()
    OUTBOUND_IP_LAST_ERROR = last_error[:500]
    log.warning("Render outbound IP detection failed safely | error=%s", OUTBOUND_IP_LAST_ERROR)


async def _outbound_ip_refresh_worker() -> None:
    while not DISCORD_SHUTDOWN_EVENT.is_set():
        try:
            await asyncio.wait_for(DISCORD_SHUTDOWN_EVENT.wait(), timeout=OUTBOUND_IP_REFRESH_INTERVAL_SECONDS)
            break
        except asyncio.TimeoutError:
            await _refresh_outbound_ip()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Outbound IP refresh worker failed safely | %r", exc)


def get_discord_token() -> str:
    return (
        os.getenv("DISCORD_TOKEN", "").strip()
        or os.getenv("DISCORD_BOT_TOKEN", "").strip()
    )


intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(command_prefix="!javis ", intents=intents, help_command=None)
ALLOWED_MENTIONS = discord.AllowedMentions.none()
_install_discord_http_telemetry()


@bot.event
async def on_ready():
    global DISCORD_LOGIN_STATE, DISCORD_LOGIN_RETRY_AFTER
    DISCORD_LOGIN_STATE = "ready"
    DISCORD_LOGIN_RETRY_AFTER = 0.0
    log.info(
        "Logged in as %s (%s) | JAVIS v%s",
        bot.user,
        bot.user.id if bot.user else "?",
        JAVIS_VERSION,
    )
    await bot.change_presence(activity=discord.Game(name="TH ↔ EN ↔ KO | TWOM"))
    await _recover_translation_rooms_from_discord()
    _ensure_translation_room_command_sync_task()


@bot.command(name="status")
async def status_command(ctx: commands.Context):
    worker_alive = ARGOS_WORKER is not None and ARGOS_WORKER.started
    await safe_context_reply(ctx,
        "JAVIS พร้อมใช้งาน ✅\n"
        f"Version: v{JAVIS_VERSION}\n"
        "Engine: Argos Translate + CTranslate2\n"
        f"Quantization: {os.getenv('ARGOS_COMPUTE_TYPE', 'auto')}\n"
        f"Device: {os.getenv('ARGOS_DEVICE_TYPE', 'cpu')}\n"
        f"Batch: {os.getenv('ARGOS_BATCH_SIZE', '1')} | Beam: {os.getenv('ARGOS_BEAM_SIZE', '2')}\n"
        f"Korean engine: {os.getenv('ARGOS_KO_ENGINE', 'argos-native')} | Korean beam: {os.getenv('ARGOS_KO_BEAM_SIZE', '4')}\n"
        f"Chunking: {os.getenv('ARGOS_CHUNK_TYPE', 'MINISBD')}\n"
        f"Argos Worker: {'ONLINE ✅' if worker_alive else 'OFFLINE ❌'}\n"
        "Languages: TH ↔ EN ↔ KO",
        mention_author=False,
        allowed_mentions=ALLOWED_MENTIONS,
    )


@bot.command(name="help")
async def help_command(ctx: commands.Context):
    await safe_context_reply(ctx,
        "JAVIS Help 📘\n"
        "• ส่งข้อความปกติ: TH→EN+KO / EN→TH+KO / KO→EN+TH\n"
        "• !javis status: ดูสถานะและ Version ของบอท\n"
        "• !javis reload: โหลด TWOM Dictionary ใหม่ (ต้องมี Manage Server)\n"
        "• !javis help: แสดงคำสั่งนี้",
        mention_author=False,
        allowed_mentions=ALLOWED_MENTIONS,
    )


@bot.command(name="reload")
@commands.has_guild_permissions(manage_guild=True)
async def reload_command(ctx: commands.Context):
    global TWOM_DICTIONARY
    try:
        TWOM_DICTIONARY = load_dictionary()
    except Exception as exc:
        log.exception("Dictionary reload failed")
        await safe_context_reply(ctx,
            f"โหลด TWOM Dictionary ไม่สำเร็จ: `{exc}`",
            mention_author=False,
            allowed_mentions=ALLOWED_MENTIONS,
        )
        return
    await safe_context_reply(ctx,
        f"โหลด TWOM Dictionary ใหม่แล้ว ✅ ({len(TWOM_DICTIONARY)} entries)",
        mention_author=False,
        allowed_mentions=ALLOWED_MENTIONS,
    )


async def _sync_translation_room_commands_once() -> None:
    """Register room-management slash commands once and remove stale global duplicates."""
    global TRANSLATION_ROOM_COMMAND_SYNC_STATE, TRANSLATION_ROOM_COMMAND_SYNC_RETRY_AFTER
    configured_guild_id = os.getenv("DISCORD_GUILD_ID", "").strip()

    if _discord_http_quarantined():
        TRANSLATION_ROOM_COMMAND_SYNC_STATE = "quarantined"
        log.warning("Translation room slash-command sync skipped during Discord 429 quarantine | no HTTP sent")
        return

    async def _do_sync() -> int:
        if configured_guild_id.isdigit() and int(configured_guild_id) > 0:
            guild = discord.Object(id=int(configured_guild_id))
            # The decorators define these commands globally in the local tree. Copy
            # exactly those commands to the target guild, then remove the global
            # copies remotely so Discord shows each command only once in the guild.
            bot.tree.copy_global_to(guild=guild)
            synced = await bot.tree.sync(guild=guild)

            # Remove only JAVIS's three room-management commands from the global
            # scope. This preserves any unrelated global application commands that
            # might exist on the same Discord application. The following global sync
            # deletes the stale global copies that caused each command to appear twice
            # when the guild-scoped copies were added.
            for command_name in ("setroom", "delroom", "roomlist", "hivenotice"):
                bot.tree.remove_command(command_name, guild=None, type=discord.AppCommandType.chat_input)
            await bot.tree.sync()
            TRANSLATION_ROOM_COMMAND_SYNC_STATE = "synced_guild_global_javis_commands_cleared"
            return len(synced)
        synced = await bot.tree.sync()
        TRANSLATION_ROOM_COMMAND_SYNC_STATE = "synced_global"
        return len(synced)

    try:
        count = await _do_sync()
        log.info(
            "Translation room slash commands synced | commands=%d | scope=%s | global_duplicates_cleared=%s",
            count,
            "guild" if configured_guild_id.isdigit() and int(configured_guild_id) > 0 else "global",
            "yes" if configured_guild_id.isdigit() and int(configured_guild_id) > 0 else "no",
        )
        TRANSLATION_ROOM_COMMAND_SYNC_RETRY_AFTER = 0.0
        return
    except discord.HTTPException as exc:
        if getattr(exc, "status", None) != 429:
            TRANSLATION_ROOM_COMMAND_SYNC_STATE = "sync_failed"
            log.warning(
                "Translation room slash-command sync failed safely | status=%s | %r",
                getattr(exc, "status", None),
                exc,
            )
            return

        retry_after, _ = _discord_retry_after_seconds(exc, 60.0)
        TRANSLATION_ROOM_COMMAND_SYNC_RETRY_AFTER = retry_after
        TRANSLATION_ROOM_COMMAND_SYNC_STATE = "quarantined"
        log.warning(
            "Translation room slash-command sync rate-limited | retry_after=%.1fs | quarantining | no retry will be sent",
            retry_after,
        )
        try:
            _record_discord_outbound_429(exc, context="startup:translation-room-command-sync")
        except Exception:
            pass
        return
    except Exception as exc:
        TRANSLATION_ROOM_COMMAND_SYNC_STATE = "sync_failed"
        TRANSLATION_ROOM_COMMAND_SYNC_RETRY_AFTER = 0.0
        log.warning("Translation room slash-command sync failed safely | %r", exc)


def _ensure_translation_room_command_sync_task() -> None:
    global TRANSLATION_ROOM_COMMAND_SYNC_STARTED
    if TRANSLATION_ROOM_COMMAND_SYNC_STARTED:
        return
    TRANSLATION_ROOM_COMMAND_SYNC_STARTED = True
    asyncio.create_task(
        _sync_translation_room_commands_once(),
        name="javis-translation-room-command-sync",
    )


async def _safe_interaction_message(
    interaction: discord.Interaction,
    content: str,
    *,
    ephemeral: bool = True,
) -> bool:
    """Best-effort interaction response for room-management commands."""
    if interaction.response.is_done():
        return False
    remaining = _discord_outbound_block_remaining()
    if _discord_http_quarantined() or remaining > 0:
        log.warning(
            "Discord room-management interaction skipped during outbound quarantine/cooldown | remaining=%.1fs | no HTTP sent",
            remaining,
        )
        return False
    try:
        await asyncio.wait_for(
            interaction.response.send_message(
                content,
                ephemeral=ephemeral,
                allowed_mentions=ALLOWED_MENTIONS,
            ),
            timeout=5,
        )
        return True
    except asyncio.TimeoutError:
        log.warning("Discord room-management interaction timed out safely")
    except discord.HTTPException as exc:
        if getattr(exc, "status", None) == 429:
            _record_discord_outbound_429(exc, context="translation-room:interaction")
        else:
            log.warning(
                "Discord room-management interaction failed | status=%s",
                getattr(exc, "status", None),
            )
    except Exception as exc:
        log.warning("Discord room-management interaction failed safely | %r", exc)
    return False


# ---------------------------------------------------------------------------
# JARVIS /hivenotice — native paste or webpage, Thai translation.
# Pasted text is translated only; webpage workflow retains its existing summary.
# Uses the existing Argos/CTranslate2 worker and TRANSLATION_LOCK; no proxy bot,
# external translation provider, additional Gateway, or new package is required.
# ---------------------------------------------------------------------------
try:
    NOTICE_MAX_INPUT_CHARS = min(6000, max(500, int(os.getenv("NOTICE_MAX_INPUT_CHARS", "3500"))))
except (TypeError, ValueError):
    NOTICE_MAX_INPUT_CHARS = 3500
try:
    # Maximum extracted article text. Reject oversize pages rather than silently
    # truncating content and incorrectly claiming that the whole page was translated.
    NOTICE_MAX_PAGE_CHARS = min(30000, max(5000, int(os.getenv("NOTICE_MAX_PAGE_CHARS", "20000"))))
except (TypeError, ValueError):
    NOTICE_MAX_PAGE_CHARS = 20000
try:
    NOTICE_MAX_PAGE_BYTES = min(4 * 1024 * 1024, max(256 * 1024, int(os.getenv("NOTICE_MAX_PAGE_BYTES", str(2 * 1024 * 1024)))))
except (TypeError, ValueError):
    NOTICE_MAX_PAGE_BYTES = 2 * 1024 * 1024
try:
    NOTICE_FETCH_TIMEOUT_SECONDS = min(30, max(5, int(os.getenv("NOTICE_FETCH_TIMEOUT_SECONDS", "15"))))
except (TypeError, ValueError):
    NOTICE_FETCH_TIMEOUT_SECONDS = 15
NOTICE_MAX_REDIRECTS = 3
NOTICE_TRANSLATION_CHUNK_CHARS = 2600
NOTICE_DISCORD_MESSAGE_LIMIT = 1900
NOTICE_SEND_SPACING_SECONDS = 1.1
NOTICE_SEND_LOCK = asyncio.Lock()
NOTICE_FETCH_LOCK = asyncio.Lock()
try:
    NOTICE_TRANSLATION_MIN_OUTPUT_RATIO = min(
        0.35, max(0.05, float(os.getenv("NOTICE_TRANSLATION_MIN_OUTPUT_RATIO", "0.12")))
    )
except (TypeError, ValueError):
    NOTICE_TRANSLATION_MIN_OUTPUT_RATIO = 0.12
NOTICE_TRANSLATION_RATIO_CHECK_MIN_SOURCE_CHARS = 500

# Only strong, user-visible challenge phrases are treated as CAPTCHA/anti-bot.
# Generic words such as "security" or "verification" alone are deliberately
# insufficient to avoid rejecting legitimate notices that discuss security.
NOTICE_CHALLENGE_PATTERNS = (
    (r"please\s+select\s+the\s+checkbox.{0,100}(?:security|verification)", "security-checkbox"),
    (r"(?:security|verification).{0,100}please\s+select\s+the\s+checkbox", "security-checkbox"),
    (r"please\s+(?:complete|solve)\s+(?:the\s+)?(?:captcha|recaptcha|hcaptcha)", "captcha"),
    (r"verify\s+you\s+are\s+(?:human|not\s+a\s+robot)", "human-verification"),
    (r"checking\s+your\s+browser\s+before\s+accessing", "browser-challenge"),
    (r"보안\s*절차.{0,80}체크박스.{0,40}(?:선택|체크)", "korean-security-checkbox"),
    (r"보안\s*확인.{0,80}(?:체크박스|캡차|인증)", "korean-security-verification"),
    (r"로봇이\s*아닙니다.{0,80}(?:확인|선택|체크)", "korean-human-verification"),
    (r"กรุณาเลือก.{0,80}(?:ช่อง|กล่อง).{0,50}(?:ความปลอดภัย|ยืนยันตัวตน)", "thai-security-checkbox"),
    (r"ยืนยันว่า.{0,80}(?:ไม่ใช่หุ่นยนต์|เป็นมนุษย์)", "thai-human-verification"),
)


class NoticePageFetchError(Exception):
    """Expected, user-safe error while retrieving or extracting a notice page."""


class NoticeTranslationQualityError(Exception):
    """Raised when the translation output is suspiciously shorter than its source."""


class _PublicOnlyResolver(aiohttp.abc.AbstractResolver):
    """Resolve hosts only to globally routable addresses to block SSRF targets."""

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET):
        loop = asyncio.get_running_loop()
        records = await loop.getaddrinfo(
            host,
            port,
            family=family,
            type=socket.SOCK_STREAM,
        )
        if not records:
            raise OSError("hostname did not resolve")

        resolved = []
        seen = set()
        for record_family, _socktype, proto, _canonname, sockaddr in records:
            raw_ip = str(sockaddr[0]).split("%", 1)[0]
            try:
                address = ipaddress.ip_address(raw_ip)
            except ValueError as exc:
                raise OSError("DNS returned an invalid IP address") from exc
            # Fail closed if ANY address is non-public; do not allow a mixed public/private DNS answer.
            if not address.is_global:
                raise OSError("hostname resolved to a non-public IP address")
            key = (str(address), int(sockaddr[1]), record_family)
            if key in seen:
                continue
            seen.add(key)
            resolved.append({
                "hostname": host,
                "host": str(address),
                "port": int(sockaddr[1]),
                "family": record_family,
                "proto": proto,
                "flags": 0,
            })
        if not resolved:
            raise OSError("hostname has no usable public IP address")
        return resolved

    async def close(self) -> None:
        return None


def _validate_notice_url_syntax(raw_url: str) -> str:
    """Validate and normalize one HTTPS URL before any outbound request."""
    value = str(raw_url or "").strip()
    if len(value) > 2048:
        raise NoticePageFetchError("ลิงก์ยาวเกิน 2,048 ตัวอักษร")
    if any(ord(char) < 32 for char in value) or any(char.isspace() for char in value):
        raise NoticePageFetchError("รูปแบบ URL ไม่ถูกต้อง กรุณาส่งลิงก์ HTTPS เพียงลิงก์เดียว")
    if any(char in value for char in '<>\\"{}|^`'):
        raise NoticePageFetchError("URL มีอักขระที่ไม่อนุญาต")
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise NoticePageFetchError("รูปแบบ URL หรือหมายเลข Port ไม่ถูกต้อง") from exc

    if parsed.scheme.lower() != "https":
        raise NoticePageFetchError("รองรับเฉพาะลิงก์ HTTPS เพื่อป้องกันการส่งข้อมูลผ่านการเชื่อมต่อที่ไม่เข้ารหัส")
    if not hostname or parsed.username is not None or parsed.password is not None:
        raise NoticePageFetchError("URL ต้องมีชื่อเว็บไซต์และห้ามฝัง username/password ไว้ในลิงก์")
    if port not in (None, 443):
        raise NoticePageFetchError("อนุญาตเฉพาะ HTTPS Port 443 เท่านั้น")

    hostname = hostname.rstrip(".").lower()
    if not hostname or hostname in {"localhost", "metadata", "metadata.google.internal"}:
        raise NoticePageFetchError("ไม่อนุญาตให้เข้าถึง Host ภายในหรือ localhost")
    if hostname.endswith((".localhost", ".local", ".internal", ".test", ".invalid", ".onion")):
        raise NoticePageFetchError("ไม่อนุญาตให้เข้าถึงโดเมนภายในหรือโดเมนพิเศษ")
    if "." not in hostname:
        # Public DNS names used by notice pages should be fully-qualified.
        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            raise NoticePageFetchError("URL ต้องใช้ชื่อโดเมนสาธารณะที่สมบูรณ์")

    # IP literals are checked here; DNS names are checked again by _PublicOnlyResolver
    # at connection time, including after each redirect.
    try:
        literal = ipaddress.ip_address(hostname)
    except ValueError:
        literal = None
    if literal is not None and not literal.is_global:
        raise NoticePageFetchError("ไม่อนุญาตให้เข้าถึง IP Address ที่ไม่ใช่ Public IP")

    path = parsed.path or "/"
    normalized = urlunsplit(("https", parsed.netloc, path, parsed.query, ""))
    return normalized


class _NoticeHTMLExtractor(HTMLParser):
    """Extract visible article text and page title without scripts or page chrome."""

    VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
        "meta", "param", "source", "track", "wbr",
    }
    SKIP_TAGS = {
        "head", "script", "style", "noscript", "svg", "canvas", "nav", "footer",
        "aside", "form", "button", "select", "option", "iframe", "object", "template",
    }
    BLOCK_TAGS = {
        "address", "article", "blockquote", "div", "dl", "dt", "dd", "figcaption",
        "figure", "h1", "h2", "h3", "h4", "h5", "h6", "li", "main", "ol", "p",
        "pre", "section", "table", "tr", "ul", "br", "hr",
    }
    NOISE_RE = re.compile(
        r"(?:^|[-_\s])(?:nav|menu|footer|sidebar|social|share|related|recommend|"
        r"advert(?:isement|ising)?|ads?|cookie|banner|modal|popup|breadcrumb|pagination|comment|toolbar|widget)(?:$|[-_\s])",
        re.IGNORECASE,
    )
    CONTENT_RE = re.compile(
        r"(?:article|content|post|notice|entry|detail|news|main|description|body)",
        re.IGNORECASE,
    )

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.body_parts: list[str] = []
        self.candidates: list[dict] = []
        self.active_candidates: list[dict] = []
        self.skip_depth = 0
        self.in_title = False
        self.title_parts: list[str] = []
        self.heading_depth = 0
        self.current_heading_level = 0
        self.current_heading_parts: list[str] = []
        self.heading_candidates: dict[int, list[str]] = {1: [], 2: [], 3: []}
        self.meta_title = ""
        self.meta_description = ""

    @staticmethod
    def _attrs_map(attrs):
        return {str(key).lower(): str(value or "") for key, value in attrs}

    def _append_visible(self, value: str) -> None:
        self.body_parts.append(value)
        for candidate in self.active_candidates:
            candidate["parts"].append(value)

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr = self._attrs_map(attrs)

        if tag == "meta":
            key = (attr.get("property") or attr.get("name") or "").lower()
            content = (attr.get("content") or "").strip()
            if key in {"og:title", "twitter:title"} and content and not self.meta_title:
                self.meta_title = content
            elif key in {"description", "og:description", "twitter:description"} and content and not self.meta_description:
                self.meta_description = content
            return

        if tag == "title":
            self.in_title = True
            return

        if self.skip_depth:
            if tag not in self.VOID_TAGS:
                self.skip_depth += 1
            return

        classes = attr.get("class", "")
        element_id = attr.get("id", "")
        role = attr.get("role", "").lower()
        itemprop = attr.get("itemprop", "").lower()
        data_testid = attr.get("data-testid", "").lower()
        aria_hidden = attr.get("aria-hidden", "").lower() == "true"
        hidden = "hidden" in attr or "inert" in attr
        style = attr.get("style", "").replace(" ", "").lower()
        class_id_text = f" {classes} {element_id} "
        is_noise = bool(self.NOISE_RE.search(class_id_text))
        if tag in self.SKIP_TAGS or aria_hidden or hidden or is_noise or "display:none" in style or "visibility:hidden" in style:
            if tag not in self.VOID_TAGS:
                self.skip_depth = 1
            return

        if tag in {"h1", "h2", "h3"}:
            self.heading_depth += 1
            self.current_heading_level = int(tag[1])
            self.current_heading_parts = []

        if tag in self.BLOCK_TAGS:
            self._append_visible("\n")

        is_candidate = (
            tag in {"article", "main"}
            or role == "main"
            or bool(self.CONTENT_RE.search(classes + " " + element_id))
            or itemprop in {"articlebody", "maincontentofpage", "text"}
            or bool(self.CONTENT_RE.search(data_testid))
        )
        if is_candidate and len(self.active_candidates) < 32:
            candidate = {"tag": tag, "parts": []}
            self.candidates.append(candidate)
            self.active_candidates.append(candidate)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "title":
            self.in_title = False
            return
        if self.skip_depth:
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if tag in {"h1", "h2", "h3"}:
            if self.current_heading_level:
                heading_value = self._normalize_text(self.current_heading_parts)
                if heading_value:
                    self.heading_candidates[self.current_heading_level].append(heading_value)
            self.heading_depth = max(0, self.heading_depth - 1)
            self.current_heading_level = 0
            self.current_heading_parts = []
        if tag in self.BLOCK_TAGS:
            self._append_visible("\n")
        for index in range(len(self.active_candidates) - 1, -1, -1):
            if self.active_candidates[index]["tag"] == tag:
                del self.active_candidates[index:]
                break

    def handle_data(self, data):
        if self.in_title:
            self.title_parts.append(data)
            return
        if self.skip_depth or not data:
            return
        if self.heading_depth:
            self.current_heading_parts.append(data)
        self._append_visible(data)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    @staticmethod
    def _normalize_text(parts) -> str:
        joined = "".join(parts).replace("\xa0", " ").replace("\u200b", "")
        joined = re.sub(r"[\t\f\v ]+", " ", joined)
        lines = []
        for raw in joined.splitlines():
            line = raw.strip()
            if not line:
                if lines and lines[-1] != "":
                    lines.append("")
                continue
            line = re.sub(r"\s+", " ", line)
            # Do not deduplicate repeated lines: repeated instructions/dates can
            # be intentional content in official notices and must be preserved.
            lines.append(line)
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()

    def result(self) -> tuple[str, str, str]:
        full_text = self._normalize_text(self.body_parts)
        candidate_texts = [
            self._normalize_text(candidate["parts"])
            for candidate in self.candidates
        ]
        candidate_texts = [text for text in candidate_texts if len(text) >= 80]
        # Prefer an explicit article/main/content region. Keep the selected
        # candidate diagnostics so Hive pages can fail closed instead of using
        # a short navigation/security shell as if it were the notice body.
        best_candidate = max(candidate_texts, key=len, default="")
        self.candidate_count = len(candidate_texts)
        self.best_candidate_chars = len(best_candidate)
        self.full_text_chars = len(full_text)
        self.extraction_strategy = "article-region" if best_candidate else "visible-body"
        selected = full_text
        if best_candidate and len(best_candidate) >= max(120, int(len(full_text) * 0.20)):
            selected = best_candidate
        else:
            self.extraction_strategy = "visible-body"

        heading_title = next(
            (items[0] for level in (1, 2, 3) if (items := self.heading_candidates[level])),
            "",
        )
        title = heading_title or self.meta_title or self._normalize_text(self.title_parts)
        description = self.meta_description
        if selected and description and description not in selected:
            selected = f"{description}\n\n{selected}"
        return title[:200].strip(), selected, full_text



def _extract_notice_jsonld(document: str) -> tuple[str, str]:
    """Read articleBody/headline from static JSON-LD only; never execute scripts."""
    candidates: list[tuple[int, str, str]] = []
    script_pattern = re.compile(
        r'<script\b(?=[^>]*\btype\s*=\s*["\']application/ld\+json["\'])[^>]*>(.*?)</script\s*>',
        re.IGNORECASE | re.DOTALL,
    )

    def visit(node) -> None:
        if isinstance(node, list):
            for child in node:
                visit(child)
            return
        if not isinstance(node, dict):
            return
        node_type = node.get("@type", "")
        if isinstance(node_type, list):
            node_types = {str(value).casefold() for value in node_type}
        else:
            node_types = {str(node_type).casefold()}
        body = node.get("articleBody")
        headline = node.get("headline") or node.get("name") or ""
        if isinstance(body, str):
            clean_body = re.sub(r"<[^>]{1,300}>", " ", html_lib.unescape(body))
            clean_body = re.sub(r"\s+", " ", clean_body).strip()
            if len(clean_body) >= 80 and (not node_types or any("article" in item or item in {"webpage", "creativework"} for item in node_types)):
                candidates.append((len(clean_body), str(headline or "").strip(), clean_body))
        for key in ("@graph", "mainEntity", "mainEntityOfPage", "hasPart", "subjectOf"):
            if key in node:
                visit(node[key])

    for match in script_pattern.finditer(document or ""):
        raw_json = html_lib.unescape(match.group(1)).strip()
        if not raw_json:
            continue
        try:
            payload = json.loads(raw_json)
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
        visit(payload)

    if not candidates:
        return "", ""
    _length, title, body = max(candidates, key=lambda row: row[0])
    return title[:200].strip(), body


def _detect_notice_challenge(document: str, visible_text: str) -> str | None:
    """Detect an explicit CAPTCHA/anti-bot response without attempting to bypass it."""
    visible = html_lib.unescape(str(visible_text or ""))
    raw = html_lib.unescape(str(document or ""))
    # Strong phrases in visible page text are decisive. Raw HTML can also hold
    # the text in encoded form, but avoid matching generic script names alone.
    for pattern, label in NOTICE_CHALLENGE_PATTERNS:
        regex = re.compile(pattern, re.IGNORECASE | re.DOTALL)
        if regex.search(visible):
            return label

    visible_lower = re.sub(r"\s+", " ", visible).casefold()
    generic_challenge_text = any(phrase in visible_lower for phrase in (
        "please select the checkbox", "security procedures", "보안 확인", "체크박스", "captcha", "recaptcha", "hcaptcha",
    ))
    raw_lower = raw.casefold()
    challenge_markup = any(marker in raw_lower for marker in (
        "cf-chl-", "challenge-platform", "cf-turnstile", "hcaptcha", "g-recaptcha",
    ))
    if generic_challenge_text and challenge_markup:
        return "challenge-widget"
    return None


def _is_hive_notice_host(host: str) -> bool:
    clean = str(host or "").strip().lower().rstrip(".")
    return clean == "withhive.com" or clean.endswith(".withhive.com")


async def _fetch_notice_page(raw_url: str) -> tuple[str, str, str]:
    """Fetch one public HTTPS page, follow safe redirects, and extract its article."""
    current_url = _validate_notice_url_syntax(raw_url)
    timeout = aiohttp.ClientTimeout(
        total=NOTICE_FETCH_TIMEOUT_SECONDS,
        connect=min(6, NOTICE_FETCH_TIMEOUT_SECONDS),
        sock_read=NOTICE_FETCH_TIMEOUT_SECONDS,
    )
    resolver = _PublicOnlyResolver()
    connector = aiohttp.TCPConnector(
        resolver=resolver,
        use_dns_cache=False,
        limit=2,
        ssl=True,
    )
    headers = {
        "User-Agent": "JARVIS-NoticeReader/1.0 (+https; public article text extraction)",
        "Accept": "text/html,application/xhtml+xml,text/plain;q=0.8,*/*;q=0.1",
        "Accept-Language": "en,ko,th;q=0.8",
    }
    try:
        async with aiohttp.ClientSession(
            connector=connector,
            timeout=timeout,
            headers=headers,
            trust_env=False,
            auto_decompress=True,
        ) as session:
            for redirect_index in range(NOTICE_MAX_REDIRECTS + 1):
                parsed = urlsplit(current_url)
                host = parsed.hostname or ""
                try:
                    # Preflight DNS check for an early, readable rejection. The
                    # connector resolver repeats this check at actual connect time.
                    await resolver.resolve(host, parsed.port or 443, family=socket.AF_UNSPEC)
                except Exception as exc:
                    raise NoticePageFetchError("เว็บไซต์มี DNS/IP ที่ไม่ปลอดภัยหรือไม่สามารถค้นหา Public IP ได้") from exc

                async with session.get(
                    current_url,
                    allow_redirects=False,
                    max_redirects=0,
                ) as response:
                    if response.status in {301, 302, 303, 307, 308}:
                        location = response.headers.get("Location", "").strip()
                        if not location:
                            raise NoticePageFetchError(f"เว็บไซต์ตอบ Redirect HTTP {response.status} แต่ไม่มี Location")
                        if redirect_index >= NOTICE_MAX_REDIRECTS:
                            raise NoticePageFetchError("เว็บไซต์ Redirect หลายครั้งเกินขีดจำกัด")
                        current_url = _validate_notice_url_syntax(urljoin(current_url, location))
                        continue

                    if response.status != 200:
                        raise NoticePageFetchError(f"เว็บไซต์ตอบกลับ HTTP {response.status}; อาจต้อง Login หรือมีระบบป้องกันบอท")

                    content_type = (response.content_type or "").lower()
                    if content_type not in {"text/html", "application/xhtml+xml", "text/plain"}:
                        raise NoticePageFetchError(
                            f"รูปแบบหน้าเว็บเป็น {content_type or 'unknown'} ไม่ใช่ HTML/Text ที่รองรับ (ยังไม่รองรับ PDF หรือรูปภาพ)"
                        )

                    declared_length = response.headers.get("Content-Length")
                    if declared_length:
                        try:
                            if int(declared_length) > NOTICE_MAX_PAGE_BYTES:
                                raise NoticePageFetchError(
                                    f"หน้าเว็บมีขนาดใหญ่เกินกำหนด ({NOTICE_MAX_PAGE_BYTES // 1024} KB)"
                                )
                        except ValueError:
                            pass

                    body = bytearray()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        body.extend(chunk)
                        if len(body) > NOTICE_MAX_PAGE_BYTES:
                            raise NoticePageFetchError(
                                f"หน้าเว็บมีขนาดใหญ่เกินกำหนด ({NOTICE_MAX_PAGE_BYTES // 1024} KB)"
                            )
                    charset = response.charset or "utf-8"
                    try:
                        document = bytes(body).decode(charset, errors="replace")
                    except LookupError:
                        document = bytes(body).decode("utf-8", errors="replace")
                    final_url = current_url

                    parser_strategy = "plain-text"
                    candidate_count = 0
                    candidate_chars = 0
                    full_text = ""
                    if content_type == "text/plain":
                        title = host
                        article_text = re.sub(r"\r\n?", "\n", document).strip()
                    else:
                        extractor = _NoticeHTMLExtractor()
                        extractor.feed(document)
                        extractor.close()
                        title, article_text, full_text = extractor.result()
                        parser_strategy = extractor.extraction_strategy
                        candidate_count = extractor.candidate_count
                        candidate_chars = extractor.best_candidate_chars

                        # Static JSON-LD articleBody can contain the full notice even
                        # when the visible HTML parser cannot identify its container.
                        jsonld_title, jsonld_body = _extract_notice_jsonld(document)
                        if jsonld_body and len(jsonld_body) > len(article_text):
                            title = jsonld_title or title
                            article_text = jsonld_body
                            parser_strategy = "jsonld-articleBody"

                        title = title or host

                    article_text = re.sub(r"\n{3,}", "\n\n", article_text).strip()
                    challenge_visible_text = (
                        article_text
                        if parser_strategy in {"article-region", "jsonld-articleBody"}
                        else (full_text or article_text)
                    )
                    challenge_kind = _detect_notice_challenge(document, challenge_visible_text)
                    if challenge_kind:
                        log.warning(
                            "JARVIS notice anti-bot challenge detected | host=%s | challenge=%s | visible_chars=%d | html_bytes=%d",
                            host, challenge_kind, len(full_text or article_text), len(body),
                        )
                        raise NoticePageFetchError(
                            "เว็บไซต์แสดง CAPTCHA หรือหน้าตรวจสอบความปลอดภัยแทนเนื้อหาประกาศ JARVIS จะไม่ข้ามระบบยืนยันตัวตน กรุณาวางข้อความประกาศแทน"
                        )

                    if len(article_text) < 80:
                        raise NoticePageFetchError(
                            "อ่านเนื้อหาบทความจากหน้าเว็บไม่ได้ หรือหน้าเว็บสร้างเนื้อหาด้วย JavaScript/ต้องยืนยันตัวตน"
                        )

                    if _is_hive_notice_host(host) and parser_strategy not in {"article-region", "jsonld-articleBody"}:
                        log.warning(
                            "JARVIS Hive notice page shell rejected | host=%s | strategy=%s | visible_chars=%d | candidate_count=%d | candidate_chars=%d | html_bytes=%d",
                            host, parser_strategy, len(full_text), candidate_count, candidate_chars, len(body),
                        )
                        raise NoticePageFetchError(
                            "หน้า Hive ที่ได้รับมีเพียงโครงหน้าเว็บ/เมนู ไม่พบส่วนบทความที่ระบุได้อย่างชัดเจน อาจเป็นหน้า JavaScript หรือระบบป้องกันบอท กรุณาลองใหม่หรือวางข้อความประกาศ"
                        )

                    if len(article_text) > NOTICE_MAX_PAGE_CHARS:
                        raise NoticePageFetchError(
                            f"เนื้อหาที่ดึงได้ยาว {len(article_text):,} ตัวอักษร เกินขีดจำกัด {NOTICE_MAX_PAGE_CHARS:,}; ระบบไม่ตัดเนื้อหาทิ้งเพื่อรักษาความครบถ้วน"
                        )
                    log.info(
                        "JARVIS notice webpage extracted | host=%s | chars=%d | visible_chars=%d | candidate_count=%d | candidate_chars=%d | parser=%s | title_chars=%d | bytes=%d | content_type=%s | redirects=%d",
                        host, len(article_text), len(full_text), candidate_count, candidate_chars,
                        parser_strategy, len(title), len(body), content_type, redirect_index,
                    )
                    return title[:120], article_text, final_url

        raise NoticePageFetchError("ไม่สามารถอ่านเนื้อหาหน้าเว็บได้")
    except NoticePageFetchError:
        raise
    except asyncio.TimeoutError as exc:
        raise NoticePageFetchError("หมดเวลารอเว็บไซต์ตอบกลับ กรุณาลองใหม่ภายหลัง") from exc
    except aiohttp.ClientError as exc:
        log.warning("JARVIS notice webpage request failed safely | host=%s | error=%r", urlsplit(current_url).hostname, exc)
        raise NoticePageFetchError("เชื่อมต่อหน้าเว็บไม่ได้ เว็บไซต์อาจปฏิเสธคำขอหรือมีระบบป้องกันบอท") from exc
    except OSError as exc:
        log.warning("JARVIS notice webpage network resolution failed safely | host=%s | error=%r", urlsplit(current_url).hostname, exc)
        raise NoticePageFetchError("ไม่สามารถเชื่อมต่อ Public Website ได้อย่างปลอดภัย") from exc
    finally:
        # ClientSession owns and closes the connector and resolver.
        pass


def _is_notice_url_input(value: str) -> bool:
    # Detect any explicit URI scheme so ftp:// or other unsupported schemes are
    # rejected as links instead of being mistakenly translated as ordinary text.
    return bool(re.match(r"^[a-z][a-z0-9+.-]*://", str(value or "").strip(), re.IGNORECASE))


_NOTICE_IMPORTANCE_TERMS = (
    "ประกาศ", "กำหนดการ", "วันที่", "เวลา", "ช่วงเวลา", "เริ่ม", "สิ้นสุด",
    "ปิดปรับปรุง", "บำรุงรักษา", "อัปเดต", "อัพเดท", "เซิร์ฟเวอร์", "กิจกรรม",
    "รางวัล", "ของรางวัล", "โบนัส", "ชดเชย", "สิทธิ์", "เงื่อนไข", "เข้าร่วม",
    "เปิดให้", "ปิดให้", "ระยะเวลา", "กำหนด", "เวอร์ชัน", "ดาวน์โหลด",
)


def _notice_sentences(text: str) -> list[str]:
    """Split a translated notice into readable sentence/bullet candidates."""
    candidates: list[str] = []
    for raw_line in re.split(r"[\r\n]+", str(text or "")):
        line = raw_line.strip()
        if not line:
            continue
        line = re.sub(r"^\s*(?:[-*•▪◦‣]+|\d+[.)、])\s*", "", line).strip()
        if not line:
            continue
        parts = re.split(r"(?<=[.!?。！？])\s+", line)
        for part in parts:
            clean = re.sub(r"\s+", " ", part).strip(" \t-•*")
            if clean:
                candidates.append(clean)
    if len(candidates) == 1 and len(candidates[0]) > 300:
        # Notices copied as a single paragraph often use semicolons or separators.
        split_parts = [x.strip() for x in re.split(r"\s*[;；|]\s*", candidates[0]) if x.strip()]
        if len(split_parts) > 1:
            candidates = split_parts
    return candidates


def summarize_notice_thai(text: str, max_points: int = 4) -> list[str]:
    """Extract high-signal sentences without inventing facts or using an LLM."""
    sentences = _notice_sentences(text)
    if not sentences:
        return [str(text or "").strip()[:240]] if str(text or "").strip() else []

    def score(item: tuple[int, str]) -> tuple[float, int]:
        index, sentence = item
        lowered = sentence.casefold()
        value = min(len(sentence) / 90.0, 2.2)
        value += sum(2.5 for term in _NOTICE_IMPORTANCE_TERMS if term.casefold() in lowered)
        if re.search(r"\d", sentence):
            value += 2.0
        if re.search(r"\d{1,2}[:.]\d{2}|\d{1,2}[/-]\d{1,2}|\d{4}", sentence):
            value += 2.0
        if any(term in lowered for term in ("ต้อง", "จำเป็น", "กรุณา", "ไม่สามารถ", "จะได้รับ", "รับรางวัล")):
            value += 1.5
        return value, -index

    selected = sorted(sorted(enumerate(sentences), key=score, reverse=True)[:max_points], key=lambda row: row[0])
    points = []
    for _index, sentence in selected:
        sentence = sentence.strip()
        if len(sentence) > 260:
            sentence = sentence[:257].rstrip() + "..."
        if sentence and sentence not in points:
            points.append(sentence)
    return points


def _take_notice_chunk(text: str, limit: int) -> tuple[str, str]:
    """Take a Discord-sized prefix, preferring paragraph/word boundaries."""
    if len(text) <= limit:
        return text, ""
    cut = max(text.rfind("\n", 0, limit), text.rfind(" ", 0, limit))
    if cut < int(limit * 0.55):
        cut = limit
    head = text[:cut].rstrip()
    tail = text[cut:].lstrip()
    return head, tail


# Pasted text mode: discard image payload/markup, retain original hyperlinks only.
_NOTICE_IMAGE_EXTENSION_RE = re.compile(r"\.(?:apng|avif|bmp|gif|jpe?g|png|svg|tiff?|webp)(?:$)", re.IGNORECASE)
_NOTICE_MARKDOWN_IMAGE_RE = re.compile(
    r"!\[[^\]]*\]\(\s*(?:<([^>]+)>|([^\s)]+))(?:\s+['\"][^)]*['\"])?\s*\)",
    re.IGNORECASE,
)
_NOTICE_MARKDOWN_IMAGE_REF_RE = re.compile(r"!\[[^\]]*\]\s*\[[^\]]*\]", re.IGNORECASE)
_NOTICE_MARKDOWN_LINK_RE = re.compile(
    r"(?<!!)\[([^\]]+)\]\(\s*(?:<([^>]+)>|([^\s)]+))(?:\s+['\"][^)]*['\"])?\s*\)",
    re.IGNORECASE,
)
_NOTICE_HTML_ANCHOR_RE = re.compile(r"<a\b([^>]*)>(.*?)</a\s*>", re.IGNORECASE | re.DOTALL)
_NOTICE_HTML_HREF_RE = re.compile(r"\bhref\s*=\s*(['\"])(.*?)\1", re.IGNORECASE | re.DOTALL)
_NOTICE_RAW_URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>]*[^\s.,;:!?<>\)\]\}]", re.IGNORECASE)


def _prepare_pasted_notice_text(raw_text: str) -> tuple[str, int, int]:
    """Remove image representations, turn text links into their original URL, and retain plain URLs.

    Image alt text and image file URLs are intentionally omitted. For Markdown/HTML
    hyperlinks, only the href/target is retained so link labels are not translated.
    The existing translation span splitter protects every remaining URL verbatim.
    """
    text = str(raw_text or "")
    removed_images = 0

    # Remove complete Markdown image constructs before handling normal links.
    text, count = _NOTICE_MARKDOWN_IMAGE_RE.subn("", text)
    removed_images += count
    text, count = _NOTICE_MARKDOWN_IMAGE_REF_RE.subn("", text)
    removed_images += count

    # Remove HTML media blocks and image tags; do not download or inspect images.
    for pattern in (
        r"<picture\b[^>]*>.*?</picture\s*>",
        r"<video\b[^>]*>.*?</video\s*>",
        r"<audio\b[^>]*>.*?</audio\s*>",
        r"<img\b[^>]*>",
        r"<source\b[^>]*>",
    ):
        text, count = re.subn(pattern, "", text, flags=re.IGNORECASE | re.DOTALL)
        removed_images += count

    # HTML anchors become the original href only, not their translated label.
    def _html_anchor_to_url(match: re.Match) -> str:
        href_match = _NOTICE_HTML_HREF_RE.search(match.group(1) or "")
        if not href_match:
            return ""
        return html_lib.unescape(href_match.group(2).strip())

    text = _NOTICE_HTML_ANCHOR_RE.sub(_html_anchor_to_url, text)

    # Markdown links become the destination URL only.
    def _markdown_link_to_url(match: re.Match) -> str:
        target = match.group(2) or match.group(3) or ""
        return html_lib.unescape(target.strip())

    text = _NOTICE_MARKDOWN_LINK_RE.sub(_markdown_link_to_url, text)

    # Resolve reference-style Markdown links and remove their definitions.
    reference_targets: dict[str, str] = {}
    definition_re = re.compile(r"(?m)^\s*\[([^\]]+)\]:\s*(?:<([^>]+)>|(\S+))(?:\s+['\"][^\n]*['\"])?\s*$")
    def _capture_reference(match: re.Match) -> str:
        key = re.sub(r"\s+", " ", match.group(1)).strip().casefold()
        reference_targets[key] = html_lib.unescape((match.group(2) or match.group(3) or "").strip())
        return ""
    text = definition_re.sub(_capture_reference, text)

    def _replace_reference_link(match: re.Match) -> str:
        label = re.sub(r"\s+", " ", match.group(2) or match.group(1)).strip().casefold()
        target = reference_targets.get(label) or reference_targets.get((match.group(1) or "").strip().casefold())
        return target or match.group(0)

    text = re.sub(r"(?<!!)\[([^\]]+)\]\s*\[([^\]]*)\]", _replace_reference_link, text)

    # Remove any residual HTML tags while keeping visible text. Angle-bracket URLs
    # are unwrapped first so they are not mistaken for tags.
    text = re.sub(r"<\s*((?:https?://|www\.)[^>\s]+)\s*>", r"\1", text, flags=re.IGNORECASE)
    if re.search(r"</?(?:html|body|div|p|span|br|strong|em|ul|ol|li|table|tr|td|th|h[1-6])\b", text, re.IGNORECASE):
        text = re.sub(r"<[^>]{1,1000}>", " ", text)
    text = html_lib.unescape(text)

    # Direct image-file URLs are not useful translated text and must not produce
    # image previews. Normal article hyperlinks remain byte-for-byte unchanged.
    def _remove_direct_image_url(match: re.Match) -> str:
        nonlocal removed_images
        raw_url = match.group(0)
        punctuation = ""
        url = raw_url
        while url and url[-1] in ".,;:!?)]}":
            punctuation = url[-1] + punctuation
            url = url[:-1]
        check_url = url if url.lower().startswith(("http://", "https://")) else "https://" + url
        try:
            path = urlsplit(check_url).path
        except ValueError:
            path = ""
        if _NOTICE_IMAGE_EXTENSION_RE.search(path):
            removed_images += 1
            return ""
        return raw_url

    text = _NOTICE_RAW_URL_RE.sub(_remove_direct_image_url, text)
    text = text.replace("\u200b", "").replace("\xa0", " ")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n[ \t]+", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    preserved_links = len(_NOTICE_RAW_URL_RE.findall(text))
    return text, removed_images, preserved_links


def _build_pasted_translation_messages(title: str, translated: str) -> list[str]:
    """Build translated-only messages for pasted input; never add a summary or image preview."""
    body = str(translated or "").strip()
    if not body:
        raise ValueError("ไม่พบข้อความภาษาไทยสำหรับส่ง")
    # Discord angle-bracket URL formatting keeps the original URL clickable while
    # suppressing rich embeds/thumbnail previews for pasted-text output.
    body = _NOTICE_RAW_URL_RE.sub(lambda match: f"<{match.group(0)}>", body)
    safe_title = re.sub(r"[\r\n]+", " ", str(title or "คำแปลภาษาไทย")).strip() or "คำแปลภาษาไทย"
    safe_title = safe_title[:120]
    header = f"📝 **{safe_title} — คำแปลภาษาไทย**\n"
    first_limit = max(300, NOTICE_DISCORD_MESSAGE_LIMIT - len(header))
    first_chunk, remainder = _take_notice_chunk(body, first_limit)
    messages = [header + first_chunk]
    continuation = 1
    while remainder:
        marker = f"📝 **คำแปลภาษาไทยต่อ ({continuation})**\n"
        chunk, remainder = _take_notice_chunk(remainder, NOTICE_DISCORD_MESSAGE_LIMIT - len(marker))
        messages.append(marker + chunk)
        continuation += 1
    return messages


def _build_notice_messages(title: str, translated: str, source_url: str | None = None) -> list[str]:
    safe_title = re.sub(r"[\r\n]+", " ", str(title or "ประกาศ")).strip() or "ประกาศ"
    safe_title = safe_title[:120]
    points = summarize_notice_thai(translated)
    summary = "\n".join(f"• {point}" for point in points) if points else "• ไม่สามารถแยกประเด็นย่อยจากข้อความได้"
    source_line = ""
    if source_url:
        parsed_source = urlsplit(source_url)
        if len(source_url) <= 250:
            source_line = f"🔗 ต้นฉบับ: <{source_url}>\n"
        else:
            source_line = f"🔗 ต้นฉบับ: {parsed_source.hostname or 'เว็บไซต์ต้นทาง'} (URL ยาว)\n"
    header = f"📰 **{safe_title}**\n{source_line}**สรุปสาระสำคัญ**\n{summary}\n\n**คำแปลภาษาไทย**\n"
    first_limit = max(300, NOTICE_DISCORD_MESSAGE_LIMIT - len(header))
    first_chunk, remainder = _take_notice_chunk(translated, first_limit)
    messages = [header + first_chunk]
    continuation = 1
    while remainder:
        marker = f"📰 **{safe_title} — คำแปลต่อ ({continuation})**\n"
        chunk, remainder = _take_notice_chunk(remainder, NOTICE_DISCORD_MESSAGE_LIMIT - len(marker))
        messages.append(marker + chunk)
        continuation += 1
    return messages


def _split_notice_translation_chunks(text: str, limit: int = NOTICE_TRANSLATION_CHUNK_CHARS) -> list[str]:
    """Split a long page at paragraph/word boundaries before loading Argos workers."""
    remaining = str(text or "").strip()
    chunks: list[str] = []
    while remaining:
        chunk, remaining = _take_notice_chunk(remaining, limit)
        if not chunk:
            chunk = remaining[:limit]
            remaining = remaining[len(chunk):].lstrip()
        if chunk:
            chunks.append(chunk)
    return chunks


async def _translate_notice_to_thai(source_text: str) -> tuple[str, str]:
    """Translate every bounded chunk and reject suspiciously incomplete output."""
    source_language = detect_language(source_text)
    clean_text = strip_language_prefix(source_text).strip()
    if not clean_text:
        raise ValueError("ข้อความประกาศว่างเปล่า")

    if source_language == "th":
        log.info(
            "JARVIS notice translation bypass | source=th | source_chars=%d | translated_chars=%d | chunks=0",
            len(clean_text), len(clean_text),
        )
        return source_language, clean_text

    chunks = _split_notice_translation_chunks(clean_text)
    if not chunks:
        raise ValueError("ไม่พบข้อความสำหรับแปลหลังแบ่ง Chunk")
    translated_chunks: list[str] = []
    total_source_chars = 0
    total_translated_chars = 0
    log.info(
        "JARVIS notice translation started | source=%s | chars=%d | chunks=%d | chunk_limit=%d | min_output_ratio=%.3f",
        source_language, len(clean_text), len(chunks), NOTICE_TRANSLATION_CHUNK_CHARS,
        NOTICE_TRANSLATION_MIN_OUTPUT_RATIO,
    )

    # Hold the shared lock for the full page so the 512 MB Argos worker is never
    # contended by auto-translation while a notice is being translated.
    async with TRANSLATION_LOCK:
        for index, chunk in enumerate(chunks, start=1):
            log.info(
                "JARVIS notice translation chunk start | source=%s | chunk=%d/%d | source_chars=%d",
                source_language, index, len(chunks), len(chunk),
            )
            if source_language == "en":
                translated = await asyncio.to_thread(translate_sync, chunk, "en", "th")
            else:
                english = await asyncio.to_thread(translate_sync, chunk, "ko", "en")
                if not english or not english.strip():
                    raise RuntimeError(f"Korean-to-English translation returned an empty result in chunk {index}")
                log.info(
                    "JARVIS notice translation pivot | chunk=%d/%d | korean_chars=%d | english_chars=%d",
                    index, len(chunks), len(chunk), len(english),
                )
                translated = await asyncio.to_thread(translate_sync, english, "en", "th")
            translated = str(translated or "").strip()
            if not translated:
                raise RuntimeError(f"Thai translation returned an empty result in chunk {index}")

            output_ratio = len(translated) / max(1, len(chunk))
            if (
                len(chunk) >= NOTICE_TRANSLATION_RATIO_CHECK_MIN_SOURCE_CHARS
                and output_ratio < NOTICE_TRANSLATION_MIN_OUTPUT_RATIO
            ):
                log.error(
                    "JARVIS notice translation quality rejected | source=%s | chunk=%d/%d | source_chars=%d | translated_chars=%d | output_ratio=%.4f | minimum_ratio=%.4f",
                    source_language, index, len(chunks), len(chunk), len(translated),
                    output_ratio, NOTICE_TRANSLATION_MIN_OUTPUT_RATIO,
                )
                raise NoticeTranslationQualityError(
                    f"ผลแปล Chunk {index}/{len(chunks)} สั้นผิดปกติ ({len(translated):,}/{len(chunk):,} ตัวอักษร) ระบบหยุดก่อนเผยแพร่เพื่อป้องกันคำแปลไม่ครบ"
                )

            translated_chunks.append(translated)
            total_source_chars += len(chunk)
            total_translated_chars += len(translated)
            log.info(
                "JARVIS notice translation chunk complete | source=%s | chunk=%d/%d | source_chars=%d | translated_chars=%d | output_ratio=%.4f | status=ok",
                source_language, index, len(chunks), len(chunk), len(translated), output_ratio,
            )

    if len(translated_chunks) != len(chunks):
        raise NoticeTranslationQualityError(
            f"แปลสำเร็จเพียง {len(translated_chunks)}/{len(chunks)} Chunk; ไม่เผยแพร่ผลลัพธ์บางส่วน"
        )

    translated_page = "\n\n".join(translated_chunks).strip()
    if not translated_page:
        raise RuntimeError("ตัวแปลไม่ส่งผลลัพธ์ภาษาไทยกลับมา")
    total_ratio = total_translated_chars / max(1, total_source_chars)
    log.info(
        "JARVIS notice translation verified | source=%s | chunks_complete=%d/%d | source_chars=%d | translated_chars=%d | output_ratio=%.4f",
        source_language, len(translated_chunks), len(chunks), total_source_chars,
        total_translated_chars, total_ratio,
    )
    return source_language, translated_page


async def _safe_hivenotice_defer(interaction: discord.Interaction) -> bool:
    """Acknowledge the interaction once before starting a potentially long translation."""
    if interaction.response.is_done():
        return False
    remaining = _discord_outbound_block_remaining()
    if _discord_http_quarantined() or remaining > 0:
        log.warning("JARVIS /hivenotice defer skipped during Discord REST quarantine | remaining=%.1fs", remaining)
        return False
    try:
        token = DISCORD_REQUEST_CONTEXT.set("hivenotice:interaction-defer")
        try:
            await asyncio.wait_for(interaction.response.defer(ephemeral=True, thinking=True), timeout=5)
        finally:
            DISCORD_REQUEST_CONTEXT.reset(token)
        return True
    except asyncio.TimeoutError:
        log.warning("JARVIS /hivenotice interaction defer timed out | no retry HTTP request will be sent")
    except discord.HTTPException as exc:
        if getattr(exc, "status", None) == 429:
            _record_discord_outbound_429(exc, context="hivenotice:interaction-defer")
        else:
            log.warning("JARVIS /hivenotice defer failed | status=%s", getattr(exc, "status", None))
    except Exception as exc:
        log.warning("JARVIS /hivenotice defer failed safely | %r", exc)
    return False


async def _safe_hivenotice_followup(interaction: discord.Interaction, content: str) -> bool:
    """Send a single ephemeral completion message without retrying Discord HTTP."""
    remaining = _discord_outbound_block_remaining()
    if _discord_http_quarantined() or remaining > 0:
        log.warning("JARVIS /hivenotice followup skipped during Discord REST quarantine | remaining=%.1fs", remaining)
        return False
    try:
        token = DISCORD_REQUEST_CONTEXT.set("hivenotice:interaction-followup")
        try:
            await asyncio.wait_for(
                interaction.followup.send(content, ephemeral=True, allowed_mentions=ALLOWED_MENTIONS),
                timeout=15,
            )
        finally:
            DISCORD_REQUEST_CONTEXT.reset(token)
        return True
    except asyncio.TimeoutError:
        log.warning("JARVIS /hivenotice followup timed out | no retry HTTP request will be sent")
    except discord.HTTPException as exc:
        if getattr(exc, "status", None) == 429:
            _record_discord_outbound_429(exc, context="hivenotice:interaction-followup")
        else:
            log.warning("JARVIS /hivenotice followup failed | status=%s", getattr(exc, "status", None))
    except Exception as exc:
        log.warning("JARVIS /hivenotice followup failed safely | %r", exc)
    return False


async def _safe_hivenotice_channel_send(channel: discord.TextChannel, content: str) -> bool:
    """Single-attempt send to the selected channel; a 429 arms the existing quarantine."""
    remaining = _discord_outbound_block_remaining()
    if _discord_http_quarantined() or remaining > 0:
        log.warning("JARVIS /hivenotice channel send skipped during Discord REST quarantine | remaining=%.1fs", remaining)
        return False
    try:
        token = DISCORD_REQUEST_CONTEXT.set("hivenotice:channel-send")
        try:
            await asyncio.wait_for(
                channel.send(content, allowed_mentions=ALLOWED_MENTIONS),
                timeout=20,
            )
        finally:
            DISCORD_REQUEST_CONTEXT.reset(token)
        return True
    except asyncio.TimeoutError:
        log.warning("JARVIS /hivenotice channel send timed out | channel=%s | no retry HTTP request will be sent", getattr(channel, "id", "?"))
    except discord.HTTPException as exc:
        if getattr(exc, "status", None) == 429:
            _record_discord_outbound_429(exc, context="hivenotice:channel-send")
        else:
            log.warning("JARVIS /hivenotice channel send failed | channel=%s | status=%s", getattr(channel, "id", "?"), getattr(exc, "status", None))
    except Exception as exc:
        log.warning("JARVIS /hivenotice channel send failed safely | channel=%s | %r", getattr(channel, "id", "?"), exc)
    return False


@bot.tree.command(name="hivenotice", description="วางข้อความเพื่อแปลไทย หรือส่งลิงก์ประกาศไปยังห้องที่เลือก")
@app_commands.describe(
    notice_text="วางข้อความเพื่อแปลไทยโดยไม่สรุป หรือ URL แบบ HTTPS ของหน้าเว็บ",
    channel="เลือกห้องส่งผลลัพธ์ (ไม่เลือก = ห้องที่เรียกคำสั่ง)",
    notice_title="หัวข้อประกาศ (ไม่บังคับ)",
)
async def hivenotice_command(
    interaction: discord.Interaction,
    notice_text: str,
    channel: discord.TextChannel = None,
    notice_title: str = None,
) -> None:
    """Translate pasted notice text or a public HTTPS webpage; SKYNET is not involved."""
    guild = interaction.guild
    if guild is None:
        await _safe_interaction_message(interaction, "❌ คำสั่งนี้ใช้ได้เฉพาะภายใน Discord Server")
        return

    user_permissions = getattr(interaction.user, "guild_permissions", None)
    if not (getattr(user_permissions, "manage_messages", False) or getattr(user_permissions, "administrator", False)):
        await _safe_interaction_message(interaction, "❌ คำสั่งนี้ต้องมีสิทธิ์ Manage Messages หรือ Administrator")
        return

    source_input = str(notice_text or "").strip()
    if not source_input:
        await _safe_interaction_message(interaction, "❌ กรุณาวางข้อความประกาศหรือ URL แบบ HTTPS ในช่อง notice_text")
        return
    if len(source_input) > NOTICE_MAX_INPUT_CHARS:
        await _safe_interaction_message(
            interaction,
            f"❌ ข้อความหรือลิงก์ยาวเกินกำหนด ({len(source_input):,}/{NOTICE_MAX_INPUT_CHARS:,} ตัวอักษร)",
        )
        return
    if notice_title and len(notice_title) > 120:
        await _safe_interaction_message(interaction, "❌ หัวข้อประกาศยาวเกิน 120 ตัวอักษร")
        return

    is_url = _is_notice_url_input(source_input)
    if is_url:
        try:
            normalized_url = _validate_notice_url_syntax(source_input)
        except NoticePageFetchError as exc:
            await _safe_interaction_message(interaction, f"❌ ลิงก์ไม่ผ่านการตรวจสอบ: {exc}")
            return
    else:
        normalized_url = None
        if len(source_input) > NOTICE_MAX_INPUT_CHARS:
            await _safe_interaction_message(
                interaction,
                f"❌ ข้อความยาวเกินกำหนด ({len(source_input):,}/{NOTICE_MAX_INPUT_CHARS:,} ตัวอักษร)",
            )
            return
        pasted_text, pasted_images_removed, pasted_links_preserved = _prepare_pasted_notice_text(source_input)
        if not pasted_text:
            await _safe_interaction_message(
                interaction,
                "❌ ไม่พบข้อความที่แปลได้หลังข้ามรูปภาพแล้ว กรุณาวางข้อความหรือแนบลิงก์ข้อความต้นฉบับ",
            )
            return

    target_channel = channel
    if target_channel is None and isinstance(interaction.channel, discord.TextChannel):
        target_channel = interaction.channel
    if target_channel is None:
        await _safe_interaction_message(interaction, "❌ กรุณาเลือกห้องในช่อง channel หรือเรียกคำสั่งจากห้อง Text ที่ต้องการ")
        return
    if getattr(getattr(target_channel, "guild", None), "id", None) != guild.id:
        await _safe_interaction_message(interaction, "❌ ห้องปลายทางต้องอยู่ในเซิร์ฟเวอร์เดียวกับที่เรียกใช้คำสั่ง")
        return

    bot_member = getattr(guild, "me", None)
    if bot_member is None:
        await _safe_interaction_message(interaction, "❌ ตรวจสอบสิทธิ์ของ JARVIS ในห้องปลายทางไม่ได้")
        return
    channel_permissions = target_channel.permissions_for(bot_member)
    if not getattr(channel_permissions, "view_channel", False) or not getattr(channel_permissions, "send_messages", False):
        await _safe_interaction_message(interaction, "❌ JARVIS ต้องมีสิทธิ์ View Channel และ Send Messages ในห้องปลายทาง")
        return

    if not await _safe_hivenotice_defer(interaction):
        log.warning("JARVIS /hivenotice stopped before processing | interaction=%s | no second ACK attempted", interaction.id)
        return

    source_text = source_input
    resolved_title = str(notice_title or "").strip() or "ประกาศ"
    source_url = None
    source_kind = "pasted-text"
    try:
        if normalized_url:
            source_kind = "webpage"
            async with NOTICE_FETCH_LOCK:
                fetched_title, source_text, source_url = await _fetch_notice_page(normalized_url)
            if not notice_title:
                resolved_title = fetched_title or "ประกาศ"
            log.info(
                "JARVIS /hivenotice webpage ready | guild=%s | user=%s | host=%s | chars=%d",
                guild.id, interaction.user.id, urlsplit(source_url).hostname, len(source_text),
            )
        else:
            source_text = pasted_text
            log.info(
                "JARVIS /hivenotice pasted text ready | guild=%s | user=%s | chars=%d | images_skipped=%d | links_preserved=%d | summary=disabled",
                guild.id, interaction.user.id, len(source_text), pasted_images_removed, pasted_links_preserved,
            )

        source_language, thai_text = await _translate_notice_to_thai(source_text)
        if source_kind == "webpage":
            # Keep the existing webpage translation/summary presentation unchanged.
            messages = _build_notice_messages(resolved_title, thai_text, source_url=source_url)
        else:
            # Pasted text is translation-only; retain original links and do not summarize.
            messages = _build_pasted_translation_messages(resolved_title, thai_text)
        sent_count = 0
        # Serialize notice batches and pace chunk sends to avoid channel-message bursts.
        async with NOTICE_SEND_LOCK:
            for message_index, message_content in enumerate(messages):
                if message_index:
                    await asyncio.sleep(NOTICE_SEND_SPACING_SECONDS)
                if not await _safe_hivenotice_channel_send(target_channel, message_content):
                    break
                sent_count += 1

        if sent_count == len(messages):
            if source_kind == "webpage":
                status_text = f"✅ JARVIS แปลและสรุปประกาศแล้ว ส่งไปยัง {target_channel.mention} เรียบร้อย ({sent_count} ข้อความ)"
            else:
                status_text = f"✅ JARVIS แปลข้อความเป็นภาษาไทยแล้ว (ไม่มีสรุป) ส่งไปยัง {target_channel.mention} เรียบร้อย ({sent_count} ข้อความ)"
        elif sent_count:
            status_text = f"⚠️ ส่งประกาศได้บางส่วน {sent_count}/{len(messages)} ข้อความ ไปยัง {target_channel.mention}; หยุดส่งเพื่อป้องกันการลองซ้ำเมื่อ Discord ตอบข้อผิดพลาด"
        else:
            status_text = "❌ JARVIS แปลเนื้อหาได้ แต่ส่งไปยังห้องปลายทางไม่สำเร็จ กรุณาตรวจสิทธิ์ห้องและ Discord Logs"

        log.info(
            "JARVIS /hivenotice completed | guild=%s | user=%s | channel=%s | source_kind=%s | source=%s | sent=%d/%d | source_chars=%d | translated_chars=%d",
            guild.id, interaction.user.id, target_channel.id, source_kind, source_language,
            sent_count, len(messages), len(source_text), len(thai_text),
        )
        await _safe_hivenotice_followup(interaction, status_text)
    except NoticePageFetchError as exc:
        log.warning(
            "JARVIS /hivenotice webpage rejected or unavailable | guild=%s | user=%s | url_host=%s | reason=%s",
            guild.id, interaction.user.id,
            urlsplit(normalized_url).hostname if normalized_url else "-", str(exc)[:300],
        )
        await _safe_hivenotice_followup(interaction, f"❌ อ่านหน้าเว็บไม่สำเร็จ: {exc}")
    except NoticeTranslationQualityError as exc:
        log.error(
            "JARVIS /hivenotice translation quality failure | guild=%s | user=%s | source_kind=%s | source_chars=%d | reason=%s | no channel message sent",
            guild.id, interaction.user.id, source_kind, len(source_text), str(exc)[:300],
        )
        await _safe_hivenotice_followup(
            interaction,
            f"❌ {exc}\nไม่มีการส่งคำแปลบางส่วนไปยังห้อง Discord กรุณาลองใหม่หรือวางข้อความประกาศโดยตรง",
        )
    except Exception as exc:
        log.exception(
            "JARVIS /hivenotice processing failed | guild=%s | user=%s | channel=%s | source_kind=%s | source_chars=%d",
            guild.id, interaction.user.id, target_channel.id, source_kind, len(source_text),
        )
        await _safe_hivenotice_followup(
            interaction,
            "❌ ประมวลผลหรือแปลเนื้อหาไม่สำเร็จ กรุณาตรวจว่า Argos models ติดตั้งครบและดู Render Logs",
        )


@bot.tree.command(name="setroom", description="กำหนดห้องที่ JAVIS จะอ่านข้อความและแปล")
@app_commands.describe(channel="เลือกห้องข้อความที่ต้องการเปิดการแปล")
@app_commands.checks.has_permissions(manage_channels=True)
async def setroom_command(interaction: discord.Interaction, channel: discord.TextChannel) -> None:
    if interaction.guild is None:
        await _safe_interaction_message(
            interaction,
            "❌ คำสั่งนี้ใช้ได้เฉพาะในเซิร์ฟเวอร์ Discord",
        )
        return

    guild_key = str(interaction.guild.id)
    async with TRANSLATION_ROOMS_IO_LOCK:
        room_ids = TRANSLATION_ROOMS.setdefault(guild_key, set())
        already_enabled = channel.id in room_ids
        room_ids.add(channel.id)
        if not already_enabled:
            await asyncio.to_thread(_save_translation_rooms_sync)

    # Always reconcile the persistent Discord marker. This also upgrades an older
    # local-only /setroom entry so the current room survives the next redeploy.
    await _persist_translation_room_marker(channel, enabled=True)

    text = (
        f"ℹ️ ห้อง {channel.mention} เปิดการแปลของ JAVIS อยู่แล้ว"
        if already_enabled
        else f"✅ เปิดการแปลของ JAVIS สำหรับห้อง {channel.mention} แล้ว"
    )
    await _safe_interaction_message(interaction, text)
    log.info(
        "Translation room enabled | guild=%s | channel=%s | changed=%s",
        interaction.guild.id,
        channel.id,
        not already_enabled,
    )


@bot.tree.command(name="delroom", description="ลบห้องออกจากรายการห้องที่ JAVIS จะแปล")
@app_commands.describe(channel="เลือกห้องข้อความที่จะปิดการแปล")
@app_commands.checks.has_permissions(manage_channels=True)
async def delroom_command(interaction: discord.Interaction, channel: discord.TextChannel) -> None:
    if interaction.guild is None:
        await _safe_interaction_message(
            interaction,
            "❌ คำสั่งนี้ใช้ได้เฉพาะในเซิร์ฟเวอร์ Discord",
        )
        return

    guild_key = str(interaction.guild.id)
    removed = False
    async with TRANSLATION_ROOMS_IO_LOCK:
        room_ids = TRANSLATION_ROOMS.get(guild_key, set())
        if channel.id in room_ids:
            room_ids.remove(channel.id)
            removed = True
            if room_ids:
                TRANSLATION_ROOMS[guild_key] = room_ids
            else:
                TRANSLATION_ROOMS.pop(guild_key, None)
            await asyncio.to_thread(_save_translation_rooms_sync)

    if removed:
        await _persist_translation_room_marker(channel, enabled=False)

    text = (
        f"✅ ลบห้อง {channel.mention} ออกจากรายการแปลแล้ว"
        if removed
        else f"ℹ️ ห้อง {channel.mention} ไม่ได้อยู่ในรายการแปล"
    )
    await _safe_interaction_message(interaction, text)
    log.info(
        "Translation room disabled | guild=%s | channel=%s | changed=%s",
        interaction.guild.id,
        channel.id,
        removed,
    )


@bot.tree.command(name="roomlist", description="ดูรายชื่อห้องที่ JAVIS เปิดการแปลไว้")
async def roomlist_command(interaction: discord.Interaction) -> None:
    if interaction.guild is None:
        await _safe_interaction_message(
            interaction,
            "❌ คำสั่งนี้ใช้ได้เฉพาะในเซิร์ฟเวอร์ Discord",
        )
        return

    room_ids = sorted(_translation_room_ids(interaction.guild.id))
    if not room_ids:
        text = "ℹ️ ยังไม่มีห้องที่เปิดการแปลของ JAVIS ในเซิร์ฟเวอร์นี้\nใช้ `/setroom` เพื่อเลือกห้อง"
    else:
        mentions = []
        stale_ids = []
        for channel_id in room_ids:
            channel = interaction.guild.get_channel(channel_id)
            if isinstance(channel, discord.TextChannel):
                mentions.append(channel.mention)
            else:
                stale_ids.append(channel_id)
        if stale_ids:
            async with TRANSLATION_ROOMS_IO_LOCK:
                current = TRANSLATION_ROOMS.get(str(interaction.guild.id), set())
                current.difference_update(stale_ids)
                if current:
                    TRANSLATION_ROOMS[str(interaction.guild.id)] = current
                else:
                    TRANSLATION_ROOMS.pop(str(interaction.guild.id), None)
                await asyncio.to_thread(_save_translation_rooms_sync)
        if mentions:
            text = "📚 ห้องที่เปิดการแปลของ JAVIS:\n" + "\n".join(
                f"• {mention}" for mention in mentions
            )
        else:
            text = "ℹ️ ไม่มีห้องที่ยังใช้งานได้ในรายการแปล\nใช้ `/setroom` เพื่อเลือกห้อง"

    await _safe_interaction_message(interaction, text)


@bot.tree.error
async def _translation_room_tree_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
) -> None:
    if isinstance(error, app_commands.MissingPermissions):
        await _safe_interaction_message(
            interaction,
            "❌ คำสั่งนี้ต้องมีสิทธิ์ Manage Channels",
        )
        return
    log.warning("Discord slash-command error | %r", error)
    await _safe_interaction_message(
        interaction,
        "❌ เกิดข้อผิดพลาดกับคำสั่ง Slash Command กรุณาลองใหม่",
    )


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.MissingPermissions):
        await safe_context_reply(ctx,
            "คำสั่งนี้ต้องมีสิทธิ์ Manage Server",
            mention_author=False,
            allowed_mentions=ALLOWED_MENTIONS,
        )
        return
    log.exception("Discord command error", exc_info=error)


def _discord_outbound_block_remaining() -> float:
    return max(0.0, DISCORD_OUTBOUND_BLOCKED_UNTIL_MONO - time.monotonic())


def _discord_http_quarantined() -> bool:
    return bool(DISCORD_QUARANTINED)


def _enter_discord_429_quarantine(*, retry_after: float, context: str, cf_ray: str = "") -> None:
    """Hard-stop further Discord HTTP attempts in this process after a 429."""
    global DISCORD_QUARANTINED
    global DISCORD_QUARANTINE_CONTEXT, DISCORD_QUARANTINE_RETRY_AFTER, DISCORD_QUARANTINE_CF_RAY
    global DISCORD_QUARANTINE_UNBLOCK_AT_UTC

    DISCORD_QUARANTINED = True
    DISCORD_QUARANTINE_CONTEXT = str(context or "-")[:500]
    DISCORD_QUARANTINE_RETRY_AFTER = max(0.0, float(retry_after or 0.0))
    DISCORD_QUARANTINE_CF_RAY = str(cf_ray or "-")[:200]
    DISCORD_QUARANTINE_UNBLOCK_AT_UTC = (
        datetime.now(timezone.utc) + timedelta(seconds=DISCORD_QUARANTINE_RETRY_AFTER)
    ).isoformat().replace("+00:00", "Z")
    log.warning(
        "Discord 429 quarantine engaged | context=%s | retry_after=%.3fs | unblock_at_utc=%s | cf_ray=%s | no further Discord HTTP requests will be attempted by this process",
        DISCORD_QUARANTINE_CONTEXT,
        DISCORD_QUARANTINE_RETRY_AFTER,
        DISCORD_QUARANTINE_UNBLOCK_AT_UTC,
        DISCORD_QUARANTINE_CF_RAY or "-",
    )


def _record_discord_outbound_429(exc: Exception, *, context: str) -> float:
    """Arm the outbound cooldown using Discord's Retry-After metadata."""
    global DISCORD_OUTBOUND_BLOCKED_UNTIL_MONO, DISCORD_OUTBOUND_BLOCKED_UNTIL_UTC
    global DISCORD_OUTBOUND_LAST_429_RETRY_AFTER, DISCORD_OUTBOUND_LAST_429_CONTEXT
    global DISCORD_OUTBOUND_LAST_CF_RAY

    retry_after = 0.0
    try:
        retry_after = float(getattr(exc, "retry_after", 0) or 0)
    except (TypeError, ValueError):
        retry_after = 0.0
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) or {}
    if retry_after <= 0:
        for key in ("Retry-After", "retry-after", "X-RateLimit-Reset-After", "x-ratelimit-reset-after"):
            raw = headers.get(key) if hasattr(headers, "get") else None
            if raw is None:
                continue
            try:
                retry_after = max(0.0, float(raw))
                break
            except (TypeError, ValueError):
                pass
    retry_after = max(1.0, retry_after)

    try:
        cf_ray = str(headers.get("CF-Ray") or headers.get("cf-ray") or "")
    except Exception:
        cf_ray = ""

    DISCORD_OUTBOUND_BLOCKED_UNTIL_MONO = max(
        DISCORD_OUTBOUND_BLOCKED_UNTIL_MONO,
        time.monotonic() + retry_after,
    )
    blocked_for_seconds = max(0.0, DISCORD_OUTBOUND_BLOCKED_UNTIL_MONO - time.monotonic())
    DISCORD_OUTBOUND_BLOCKED_UNTIL_UTC = (
        datetime.now(timezone.utc) + timedelta(seconds=blocked_for_seconds)
    ).isoformat().replace("+00:00", "Z")
    DISCORD_OUTBOUND_LAST_429_RETRY_AFTER = retry_after
    DISCORD_OUTBOUND_LAST_429_CONTEXT = context
    DISCORD_OUTBOUND_LAST_CF_RAY = cf_ray
    log.warning(
        "Discord outbound REST cooldown armed | context=%s | retry_after=%.3fs | unblock_at_utc=%s | cf_ray=%s | no fallback HTTP will be sent",
        context,
        retry_after,
        DISCORD_OUTBOUND_BLOCKED_UNTIL_UTC,
        cf_ray or "-",
    )
    _enter_discord_429_quarantine(
        retry_after=retry_after,
        context=context,
        cf_ray=cf_ray,
    )
    return retry_after


async def send_safe_translation(message: discord.Message, content: str) -> discord.Message | None:
    """Single-attempt translation send; never retry a failed Discord HTTP call."""
    remaining = _discord_outbound_block_remaining()
    if _discord_http_quarantined() or remaining > 0:
        log.warning(
            "Discord translation send skipped during outbound quarantine/cooldown | remaining=%.1fs | no HTTP sent",
            remaining,
        )
        return None
    try:
        log.info("Discord send start | channel=%s | chars=%d", getattr(message.channel, "id", "?"), len(content))
        _ctx_token = DISCORD_REQUEST_CONTEXT.set("translation:channel-send")
        try:
            sent = await asyncio.wait_for(
                message.channel.send(content, allowed_mentions=ALLOWED_MENTIONS),
                timeout=20,
            )
        finally:
            DISCORD_REQUEST_CONTEXT.reset(_ctx_token)
        log.info("Discord send complete | channel=%s | chars=%d", getattr(message.channel, "id", "?"), len(content))
        return sent
    except asyncio.TimeoutError:
        log.warning("Discord translation send timed out safely; no fallback HTTP request will be sent")
    except discord.HTTPException as exc:
        if getattr(exc, "status", None) == 429:
            _record_discord_outbound_429(exc, context="translation:channel-send")
        else:
            log.warning(
                "Discord translation send HTTP failed | status=%s | no fallback HTTP request will be sent",
                getattr(exc, "status", None),
            )
    except Exception as exc:
        log.warning("Discord translation send failed safely | %r | no fallback HTTP request will be sent", exc)
    return None


async def edit_safe_translation(sent_message: discord.Message, content: str) -> bool:
    """Single-attempt progressive edit; a failed HTTP call is never retried."""
    remaining = _discord_outbound_block_remaining()
    if _discord_http_quarantined() or remaining > 0:
        log.warning(
            "Discord translation edit skipped during outbound quarantine/cooldown | remaining=%.1fs | no HTTP sent",
            remaining,
        )
        return False
    try:
        _ctx_token = DISCORD_REQUEST_CONTEXT.set("translation:message-edit")
        try:
            await asyncio.wait_for(
                sent_message.edit(content=content, allowed_mentions=ALLOWED_MENTIONS),
                timeout=20,
            )
        finally:
            DISCORD_REQUEST_CONTEXT.reset(_ctx_token)
        return True
    except asyncio.TimeoutError:
        log.warning("Discord translation edit timed out safely; no fallback HTTP request will be sent")
    except discord.HTTPException as exc:
        if getattr(exc, "status", None) == 429:
            _record_discord_outbound_429(exc, context="translation:message-edit")
        else:
            log.warning(
                "Discord translation edit HTTP failed | status=%s | no fallback HTTP request will be sent",
                getattr(exc, "status", None),
            )
    except Exception as exc:
        log.warning("Discord translation edit failed safely | %r | no fallback HTTP request will be sent", exc)
    return False


async def safe_context_reply(ctx: commands.Context, content: str, **kwargs) -> bool:
    """Command reply helper that never retries after a Discord 429 quarantine."""
    if _discord_http_quarantined() or _discord_outbound_block_remaining() > 0:
        log.warning("Discord command reply skipped during outbound quarantine/cooldown | no HTTP sent")
        return False
    try:
        _ctx_token = DISCORD_REQUEST_CONTEXT.set("command:reply")
        try:
            await asyncio.wait_for(
                ctx.reply(
                    content,
                    **kwargs,
                ),
                timeout=20,
            )
        finally:
            DISCORD_REQUEST_CONTEXT.reset(_ctx_token)
        return True
    except asyncio.TimeoutError:
        log.warning("Discord command reply timed out safely; no retry HTTP request will be sent")
    except discord.HTTPException as exc:
        if getattr(exc, "status", None) == 429:
            _record_discord_outbound_429(exc, context="command:reply")
        else:
            log.warning("Discord command reply HTTP failed | status=%s | no retry HTTP request will be sent", getattr(exc, "status", None))
    except Exception as exc:
        log.warning("Discord command reply failed safely | %r | no retry HTTP request will be sent", exc)
    return False


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return

    # Preserve command handling and do not translate commands.
    if message.content.startswith("!javis"):
        await bot.process_commands(message)
        return

    # Translation is opt-in per server/channel. DMs and unconfigured rooms
    # are ignored and do not trigger Argos or Discord output requests.
    if message.guild is None:
        return
    if not _is_translation_room_enabled(message.guild.id, message.channel.id):
        return

    content = message.content.strip()
    if not content or len(content) > MAX_INPUT_CHARS:
        return
    if content.startswith(("/", "$", "?")):
        return

    # URL/emoji-only messages are ignored. Mixed messages remain translatable;
    # their URL/emoji/mentions are preserved exactly and never sent through
    # the translation model.
    if not has_translatable_text_after_removing_nontext(content):
        log.info("Skipping non-translatable message | reason=url-or-emoji-only | chars=%d", len(content))
        return

    try:
        source_lang = detect_language(content)
        clean = strip_language_prefix(content).strip()
        if not clean:
            return

        # Keep the memory-safe one-target-at-a-time architecture, but expose
        # the first completed translation immediately and edit that same
        # Discord message after the second target finishes. This improves
        # perceived response time without loading two models concurrently.
        async with TRANSLATION_LOCK:
            log.info("Translating message | source=%s | chars=%d", source_lang, len(clean))

            result: dict[str, str] = {"source": source_lang, "en": "", "th": "", "ko": "", "errors": {}}
            sent_message: discord.Message | None = None

            async def run_target_async(label: str, source: str, target: str, text: str) -> str | None:
                try:
                    value = await asyncio.to_thread(translate_sync, text, source, target)
                    if not value.strip():
                        raise RuntimeError(f"Empty translation result: {source}->{target}")
                    result[label] = value
                    return value
                except Exception as exc:
                    result.setdefault("errors", {})[f"{source}->{target}"] = str(exc)
                    log.exception("Target translation failed | %s->%s", source, target)
                    return None

            def first_response(label: str) -> str:
                return f"[{LANG_NAMES[label]}] {result[label]}"

            if source_lang == "en":
                first = await run_target_async("th", "en", "th", clean)
                if first:
                    sent_message = await send_safe_translation(message, first_response("th"))
                second = await run_target_async("ko", "en", "ko", clean)
            elif source_lang == "th":
                first = await run_target_async("en", "th", "en", clean)
                if first:
                    sent_message = await send_safe_translation(message, first_response("en"))
                second = await run_target_async("ko", "en", "ko", first) if first else None
            else:
                first = await run_target_async("en", "ko", "en", clean)
                if first:
                    sent_message = await send_safe_translation(message, first_response("en"))
                second = await run_target_async("th", "en", "th", first) if first else None

            response = build_response(result)
            log.info(
                "Translation completed | source=%s | response_chars=%d | response_mode=progressive-edit",
                result["source"],
                len(response),
            )

            if sent_message is not None and len(response) <= 1900:
                if response != sent_message.content:
                    log.info(
                        "Discord edit start | channel=%s | chars=%d",
                        getattr(message.channel, "id", "?"),
                        len(response),
                    )
                    if await edit_safe_translation(sent_message, response):
                        log.info(
                            "Discord edit complete | channel=%s | chars=%d",
                            getattr(message.channel, "id", "?"),
                            len(response),
                        )
                    else:
                        return
                return

            # Fallback for unusually large output or when no first target
            # completed. This keeps the existing safe send/chunking behavior.
            if len(response) <= 1900:
                if sent_message is None:
                    await send_safe_translation(message, response)
                return

            chunks = []
            current = ""
            for line in response.splitlines():
                candidate = f"{current}\n{line}" if current else line
                if len(candidate) > 1900:
                    if current:
                        chunks.append(current)
                    current = line
                else:
                    current = candidate
            if current:
                chunks.append(current)

            if sent_message is not None:
                if not await edit_safe_translation(sent_message, chunks[0]):
                    return
                for chunk in chunks[1:]:
                    if await send_safe_translation(message, chunk) is None:
                        break
            else:
                await send_safe_translation(message, chunks[0])
                for chunk in chunks[1:]:
                    if await send_safe_translation(message, chunk) is None:
                        break
    except Exception as exc:
        log.exception("Translation failed")
        if _discord_outbound_block_remaining() > 0:
            log.warning("Translation error response suppressed during Discord outbound cooldown | no HTTP sent")
            return
        await send_safe_translation(
            message,
            "JAVIS แปลข้อความนี้ไม่สำเร็จ กรุณาลองใหม่อีกครั้ง",
        )


def _discord_retry_after_seconds(exc: object, fallback_seconds: float) -> tuple[float, str]:
    """Return Discord's requested wait time for rate limiting, with a safe fallback.

    Discord recommends honoring the retry-after / rate-limit reset values rather
    than retrying immediately. For discord.py's HTTPException we read the
    response headers; newer discord.py versions may also expose RateLimited with
    a retry_after attribute.
    """
    retry_after = getattr(exc, "retry_after", None)
    if retry_after is not None:
        try:
            value = float(retry_after)
            if value >= 0:
                return value, "discordpy-retry_after"
        except (TypeError, ValueError):
            pass

    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) or {}

    for key in ("Retry-After", "X-RateLimit-Reset-After"):
        raw = headers.get(key) if hasattr(headers, "get") else None
        if raw is None:
            continue
        try:
            value = float(raw)
            if value >= 0:
                return value, key
        except (TypeError, ValueError):
            continue

    return max(30.0, fallback_seconds), "fallback-backoff"


async def _reset_discord_client_state_after_login_error(reason: str) -> None:
    """Reset discord.py client state after a failed login attempt."""
    try:
        bot.clear()
        log.info("Discord client state reset after login error | reason=%s", reason)
    except Exception:
        log.exception("Discord client state reset after login error failed | reason=%s", reason)


async def _rebuild_discord_http_client(reason: str) -> None:
    """Replace the discord.py HTTPClient object after a failed login transport.

    v1.0.22 closed bot.http and then reused the same HTTPClient object.  In the
    production log, the next static_login() still reached an already-closed
    aiohttp ClientSession and entered a permanent ``Session is closed`` loop.

    discord.py constructs HTTPClient lazily around a ClientSession. Replacing the
    HTTPClient object itself is safer than trying to resurrect its private session
    state. This function performs only local transport cleanup; it sends no Discord
    request.
    """
    global DISCORD_LOGIN_HTTP_REBUILD_COUNT

    old_http = getattr(bot, "http", None)
    loop = asyncio.get_running_loop()

    # Preserve supported HTTPClient configuration where available. Do not reuse
    # the old connector/session after a transport failure.
    proxy = getattr(old_http, "proxy", None)
    proxy_auth = getattr(old_http, "proxy_auth", None)
    http_trace = getattr(old_http, "http_trace", None)
    max_ratelimit_timeout = getattr(old_http, "max_ratelimit_timeout", None)
    use_clock = bool(getattr(old_http, "use_clock", False))

    if old_http is not None:
        try:
            await old_http.close()
        except Exception:
            log.exception("Failed to close old Discord HTTP client | reason=%s", reason)

    try:
        from discord.http import HTTPClient

        try:
            new_http = HTTPClient(
                loop,
                None,
                proxy=proxy,
                proxy_auth=proxy_auth,
                unsync_clock=not use_clock,
                http_trace=http_trace,
                max_ratelimit_timeout=max_ratelimit_timeout,
            )
        except TypeError:
            # Compatibility fallback for an older discord.py constructor.
            new_http = HTTPClient(loop, None, proxy=proxy, proxy_auth=proxy_auth)
        bot.http = new_http
        DISCORD_LOGIN_HTTP_REBUILD_COUNT += 1
        _install_discord_http_telemetry()
        log.info(
            "Discord HTTP client object rebuilt | rebuild_count=%d | reason=%s | fresh_session=deferred_until_login",
            DISCORD_LOGIN_HTTP_REBUILD_COUNT,
            reason,
        )
    except Exception:
        log.exception("Discord HTTP client rebuild failed | reason=%s", reason)
        raise


def _discord_http_429_diagnostics(exc: Exception) -> dict[str, object]:
    """Extract only safe 429 metadata needed to identify the blocking layer."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) or {}

    def header(*names: str) -> str:
        for name in names:
            try:
                value = headers.get(name)
            except Exception:
                value = None
            if value is not None:
                return str(value)
        return ""

    text = str(getattr(exc, "text", "") or "")
    if len(text) > 500:
        text = text[:500]

    return {
        "scope": header("X-RateLimit-Scope", "x-ratelimit-scope"),
        "global": header("X-RateLimit-Global", "x-ratelimit-global").lower() == "true",
        "limit": header("X-RateLimit-Limit", "x-ratelimit-limit"),
        "remaining": header("X-RateLimit-Remaining", "x-ratelimit-remaining"),
        "reset_after": header("X-RateLimit-Reset-After", "x-ratelimit-reset-after"),
        "bucket": header("X-RateLimit-Bucket", "x-ratelimit-bucket"),
        "retry_after_header": header("Retry-After", "retry-after"),
        "cf_ray": header("CF-Ray", "cf-ray"),
        "via": header("Via", "via"),
        "server": header("Server", "server"),
        "content_type": header("Content-Type", "content-type"),
        "text": text,
    }


def _install_discord_shutdown_signal_handlers() -> None:
    """Let Render SIGTERM close the Gateway cleanly during zero-downtime handover."""
    global DISCORD_SHUTDOWN_REQUESTED
    DISCORD_SHUTDOWN_REQUESTED = False
    DISCORD_SHUTDOWN_EVENT.clear()
    loop = asyncio.get_running_loop()

    def _request_shutdown(signum):
        global DISCORD_SHUTDOWN_REQUESTED
        DISCORD_SHUTDOWN_REQUESTED = True
        try:
            signal_name = getattr(signal.Signals(signum), "name", str(signum))
        except Exception:
            signal_name = str(signum)
        log.warning("Discord shutdown requested by %s | graceful handover", signal_name)
        DISCORD_SHUTDOWN_EVENT.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _request_shutdown, sig)
        except (NotImplementedError, RuntimeError, ValueError):
            pass


async def _wait_for_discord_startup_handover() -> bool:
    """Hold only the first Gateway/REST login during a Render instance handover."""
    global DISCORD_LOGIN_STATE, DISCORD_LOGIN_RETRY_AFTER

    delay = DISCORD_STARTUP_HANDOVER_DELAY_SECONDS
    if delay <= 0:
        return True

    DISCORD_LOGIN_STATE = "handover_waiting"
    DISCORD_LOGIN_RETRY_AFTER = delay
    log.warning(
        "Discord startup handover hold | wait=%.1fs | reason=Render zero-downtime deploy protection | no Discord request sent",
        delay,
    )
    try:
        await asyncio.wait_for(DISCORD_SHUTDOWN_EVENT.wait(), timeout=delay)
        DISCORD_LOGIN_STATE = "shutdown_requested"
        DISCORD_LOGIN_RETRY_AFTER = 0.0
        return False
    except asyncio.TimeoutError:
        DISCORD_LOGIN_RETRY_AFTER = 0.0
        if DISCORD_SHUTDOWN_EVENT.is_set():
            DISCORD_LOGIN_STATE = "shutdown_requested"
            return False
        log.info("Discord startup handover hold complete | first Discord login may proceed")
        return True


async def _start_discord_with_rate_limit_retry(discord_token: str) -> None:
    """Start Discord; after any HTTP 429, record Retry-After and hard-quarantine this process without retrying."""
    global DISCORD_LOGIN_STATE, DISCORD_LOGIN_RETRY_COUNT, DISCORD_LOGIN_RETRY_AFTER
    global DISCORD_LOGIN_SESSION_RECOVERY_COUNT
    global DISCORD_LOGIN_LAST_STATUS, DISCORD_LOGIN_LAST_SCOPE, DISCORD_LOGIN_LAST_GLOBAL
    global DISCORD_LOGIN_LAST_RETRY_AFTER, DISCORD_LOGIN_LAST_CF_RAY, DISCORD_LOGIN_LAST_VIA
    global DISCORD_LOGIN_LAST_SERVER, DISCORD_LOGIN_LAST_MESSAGE

    session_recovery_backoff = 30.0
    handover_delay_done = False

    while True:
        if DISCORD_SHUTDOWN_EVENT.is_set():
            DISCORD_LOGIN_STATE = "shutdown_requested"
            DISCORD_LOGIN_RETRY_AFTER = 0.0
            return

        if not handover_delay_done:
            if not await _wait_for_discord_startup_handover():
                return
            handover_delay_done = True

        try:
            DISCORD_LOGIN_STATE = "connecting"
            DISCORD_LOGIN_RETRY_AFTER = 0.0
            await bot.start(discord_token, reconnect=True)
            DISCORD_LOGIN_STATE = "stopped"
            return
        except Exception as exc:
            is_http_429 = isinstance(exc, discord.HTTPException) and getattr(exc, "status", None) == 429
            rate_limited_type = getattr(discord, "RateLimited", None)
            is_library_ratelimited = bool(rate_limited_type) and isinstance(exc, rate_limited_type)

            if is_http_429 or is_library_ratelimited:
                DISCORD_LOGIN_RETRY_COUNT += 1
                wait_seconds, source = _discord_retry_after_seconds(exc, 0.0)
                DISCORD_LOGIN_RETRY_AFTER = wait_seconds

                diag = _discord_http_429_diagnostics(exc)
                scope = str(diag.get("scope") or "unknown")
                global_header = "true" if bool(diag.get("global")) else "false"
                DISCORD_LOGIN_LAST_STATUS = int(getattr(exc, "status", 429) or 429)
                DISCORD_LOGIN_LAST_SCOPE = scope
                DISCORD_LOGIN_LAST_GLOBAL = bool(diag.get("global"))
                DISCORD_LOGIN_LAST_RETRY_AFTER = wait_seconds
                DISCORD_LOGIN_LAST_CF_RAY = str(diag.get("cf_ray") or "")
                DISCORD_LOGIN_LAST_VIA = str(diag.get("via") or "")
                DISCORD_LOGIN_LAST_SERVER = str(diag.get("server") or "")
                DISCORD_LOGIN_LAST_MESSAGE = str(diag.get("text") or "")

                try:
                    _record_discord_outbound_429(
                        exc,
                        context="discord-api:GET /users/@me",
                    )
                except Exception:
                    pass

                DISCORD_LOGIN_STATE = "quarantined"
                log.warning(
                    "Discord login rate-limited | status=%s | scope=%s | global=%s | retry_after=%.3fs | source=%s | quarantine=yes | no retry",
                    getattr(exc, "status", 429),
                    scope,
                    global_header,
                    wait_seconds,
                    source,
                )

                log.warning(
                    "Discord 429 diagnostics | route=static_login:/users/@me | limit=%s | remaining=%s | reset_after=%ss | bucket=%s | cf_ray=%s | via=%s | server=%s | message=%s",
                    diag.get("limit") or "-",
                    diag.get("remaining") or "-",
                    diag.get("reset_after") or "-",
                    diag.get("bucket") or "-",
                    diag.get("cf_ray") or "-",
                    diag.get("via") or "-",
                    diag.get("server") or "-",
                    diag.get("text") or "-",
                )

                # Retry-After is recorded for telemetry and quarantine only.
                # Do not rebuild the HTTP client and do not retry from the same process
                # after Discord has returned HTTP 429. Keep this Render process alive
                # in quarantine so main() does not exit and trigger an automatic restart,
                # which would otherwise re-send GET /users/@me from the same blocked IP.
                DISCORD_LOGIN_RETRY_AFTER = wait_seconds
                log.warning(
                    "Discord quarantine hold active | unblock_at_utc=%s | retry_after=%.3fs | process will stay alive | no retry",
                    DISCORD_QUARANTINE_UNBLOCK_AT_UTC,
                    wait_seconds,
                )
                await DISCORD_SHUTDOWN_EVENT.wait()
                DISCORD_LOGIN_STATE = "shutdown_requested"
                DISCORD_LOGIN_RETRY_AFTER = 0.0
                return

            if isinstance(exc, RuntimeError) and "Session is closed" in str(exc):
                DISCORD_LOGIN_SESSION_RECOVERY_COUNT += 1
                DISCORD_LOGIN_STATE = "session_recovery_waiting"
                wait_seconds = min(session_recovery_backoff, 300.0)
                DISCORD_LOGIN_RETRY_AFTER = wait_seconds
                log.warning(
                    "Discord login encountered closed HTTP session | recovery_count=%d | waiting=%.1fs | keeping service alive",
                    DISCORD_LOGIN_SESSION_RECOVERY_COUNT,
                    wait_seconds,
                )
                await _rebuild_discord_http_client("closed-session")
                await _reset_discord_client_state_after_login_error("closed-session-httpclient-rebuild")
                try:
                    await asyncio.wait_for(DISCORD_SHUTDOWN_EVENT.wait(), timeout=wait_seconds)
                    DISCORD_LOGIN_STATE = "shutdown_requested"
                    DISCORD_LOGIN_RETRY_AFTER = 0.0
                    return
                except asyncio.TimeoutError:
                    pass
                session_recovery_backoff = min(session_recovery_backoff * 2.0, 300.0)
                DISCORD_LOGIN_STATE = "retrying"
                DISCORD_LOGIN_RETRY_AFTER = 0.0
                continue

            DISCORD_LOGIN_STATE = "failed"
            raise


async def main():
    global ARGOS_WORKER
    discord_token = get_discord_token()
    if not discord_token:
        raise RuntimeError(
            "Discord bot token is missing. Set DISCORD_TOKEN in Render Environment "
            "(or DISCORD_BOT_TOKEN as the compatibility name); never put the token in source code."
        )

    log.info(
        "Starting JAVIS v%s | Engine=Argos Translate + CTranslate2 | Compute=%s | Device=%s | Batch=%s | Beam=%s | KO_Engine=%s | KO_Beam=%s | Chunk=%s | Port=%s",
        JAVIS_VERSION,
        os.getenv("ARGOS_COMPUTE_TYPE", "auto"),
        os.getenv("ARGOS_DEVICE_TYPE", "cpu"),
        os.getenv("ARGOS_BATCH_SIZE", "1"),
        os.getenv("ARGOS_BEAM_SIZE", "2"),
        os.getenv("ARGOS_KO_ENGINE", "argos-native"),
        os.getenv("ARGOS_KO_BEAM_SIZE", "4"),
        os.getenv("ARGOS_CHUNK_TYPE", "MINISBD"),
        PORT,
    )

    ARGOS_WORKER = ArgosWorkerClient()
    ARGOS_WORKER.start()
    runner = await start_http_server()
    _install_discord_shutdown_signal_handlers()
    await _refresh_outbound_ip()
    global OUTBOUND_IP_REFRESH_TASK
    OUTBOUND_IP_REFRESH_TASK = asyncio.create_task(
        _outbound_ip_refresh_worker(),
        name="javis-outbound-ip-refresh",
    )
    discord_task = asyncio.create_task(
        _start_discord_with_rate_limit_retry(discord_token),
        name="javis-discord-startup",
    )
    shutdown_task = asyncio.create_task(
        DISCORD_SHUTDOWN_EVENT.wait(),
        name="javis-discord-shutdown-wait",
    )
    try:
        done, _ = await asyncio.wait(
            {discord_task, shutdown_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if shutdown_task in done:
            DISCORD_LOGIN_STATE = "shutdown_requested"
            if not bot.is_closed():
                await bot.close()
            if not discord_task.done():
                discord_task.cancel()
            await asyncio.gather(discord_task, return_exceptions=True)
        else:
            await discord_task
    finally:
        if not shutdown_task.done():
            shutdown_task.cancel()
        await asyncio.gather(shutdown_task, return_exceptions=True)
        if OUTBOUND_IP_REFRESH_TASK is not None and not OUTBOUND_IP_REFRESH_TASK.done():
            OUTBOUND_IP_REFRESH_TASK.cancel()
            await asyncio.gather(OUTBOUND_IP_REFRESH_TASK, return_exceptions=True)
        await runner.cleanup()
        if ARGOS_WORKER is not None:
            ARGOS_WORKER.shutdown()
            ARGOS_WORKER = None
        await bot.close()


if __name__ == "__main__":
    asyncio.run(main())
