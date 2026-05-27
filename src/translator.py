"""
Spanish→English assignment-name translator, backed by Bedrock
(Anthropic Claude 3 Haiku) with a DynamoDB cache.

Why this exists
---------------
Some Moodle teachers post assignment names in the language of the
class — a Spanish 4 student sees rows like "ASIGNACIÓN: Pretérito vs
Imperfecto" or "Habla del Día (Fecha: 15 de mayo)". For a parent who
doesn't speak Spanish, those names are opaque on a catchup or tutoring
report. We translate them to English so the parent can see what the
assignment was actually about — while still rendering the original
name first so it matches what the teacher uses in conversation.

Design notes
------------
* The cache is a tiny on-demand DynamoDB table. One row per source
  string (keyed by SHA1 hash of the trimmed text). We never delete
  rows — translations don't go stale, and storage is free at this
  volume.
* Misses are batched into a SINGLE Bedrock call to amortise latency.
  Claude returns a JSON map; we parse it and write each entry to
  the cache before returning.
* Heuristic skip: strings that look definitively English (ASCII-only,
  no Spanish trigger words) bypass Bedrock entirely. The translation
  result is just the original.
* Failure mode: if Bedrock or DynamoDB fail (model not enabled, IAM
  glitch, throttle), we return identity translations and log a
  warning. Reports keep rendering, just without the English subtitle.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone

log = logging.getLogger(__name__)


# Trigger words / glyphs that mark a string as Spanish enough to
# warrant a Bedrock call. Conservative on purpose — false negatives
# (we miss a translation) are cheap; false positives (translating
# already-English strings) burn Bedrock tokens.
_SPANISH_TRIGGERS = re.compile(
    r"[áéíóúñ¿¡ÁÉÍÓÚÑ]"
    r"|\b(?:asignaci[oó]n|proyecto|tarea|habla|comprensi[oó]n|"
    r"vocabulario|cap[ií]tulo|lectura|escritura|preter|imperf|"
    r"fecha|vence|cierra|del?\s+d[ií]a|de\s+entrega)\b",
    re.IGNORECASE,
)


class Translator:
    """
    DynamoDB-cached Spanish→English translator.

    Construction is cheap — boto3 clients are lazily instantiated on
    first use. The webhook can construct one per request without
    measurable overhead.
    """

    def __init__(
        self,
        table_name: str | None = None,
        model_id: str | None = None,
        region: str | None = None,
    ):
        self.table_name = table_name or os.environ.get("TRANSLATIONS_TABLE_NAME")
        self.model_id = model_id or os.environ.get(
            "TRANSLATION_MODEL_ID", "anthropic.claude-3-haiku-20240307-v1:0"
        )
        self.region = region or os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
        if not self.table_name:
            raise ValueError(
                "Translator needs a table name (TRANSLATIONS_TABLE_NAME env var or arg)."
            )
        self._table = None
        self._bedrock = None

    @property
    def table(self):
        if self._table is None:
            import boto3  # type: ignore
            self._table = boto3.resource("dynamodb").Table(self.table_name)
        return self._table

    @property
    def bedrock(self):
        if self._bedrock is None:
            import boto3  # type: ignore
            self._bedrock = boto3.client("bedrock-runtime", region_name=self.region)
        return self._bedrock

    # ---------------- public API ----------------

    def translate_names(self, names: list[str]) -> dict[str, str]:
        """
        Translate a batch of assignment names. Returns a dict mapping
        each input name → its English translation. Strings that look
        already-English (or that we can't translate) are returned as
        themselves.
        """
        result: dict[str, str] = {}
        to_translate: list[str] = []
        for raw in names:
            s = (raw or "").strip()
            if not s:
                continue
            if not _looks_spanish(s):
                result[raw] = s
                continue
            cached = self._cache_get(s)
            if cached is not None:
                result[raw] = cached
                continue
            to_translate.append(s)

        if to_translate:
            try:
                fresh = self._bedrock_translate_batch(to_translate)
            except Exception as e:
                log.warning("Bedrock translate failed (%s) — falling back to originals", e)
                fresh = {s: s for s in to_translate}
            for src, eng in fresh.items():
                eng = (eng or "").strip() or src
                self._cache_put(src, eng)
                # Map back to ANY input that produced this trimmed source.
                for raw in names:
                    if (raw or "").strip() == src:
                        result[raw] = eng

        # Backfill any inputs that weren't captured above (shouldn't
        # happen, but defensive).
        for raw in names:
            result.setdefault(raw, (raw or "").strip())
        return result

    # ---------------- cache layer ----------------

    def _cache_get(self, source: str) -> str | None:
        try:
            resp = self.table.get_item(Key={"pk": _hash(source)})
        except Exception as e:
            log.debug("translation cache get failed: %s", e)
            return None
        item = resp.get("Item")
        if not item:
            return None
        return item.get("english")

    def _cache_put(self, source: str, english: str) -> None:
        try:
            self.table.put_item(Item={
                "pk": _hash(source),
                "source": source,
                "english": english,
                "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "model_id": self.model_id,
            })
        except Exception as e:
            log.debug("translation cache put failed: %s", e)

    # ---------------- bedrock layer ----------------

    def _bedrock_translate_batch(self, names: list[str]) -> dict[str, str]:
        """
        Single Bedrock call returning a JSON object mapping each
        input string → its English translation. The model is
        instructed to keep proper nouns / numbers untouched and to
        preserve any English fragments already present.
        """
        prompt = _build_translation_prompt(names)
        body = {
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": 1024,
            "temperature": 0.0,
            "messages": [{"role": "user", "content": prompt}],
        }
        resp = self.bedrock.invoke_model(
            modelId=self.model_id,
            contentType="application/json",
            accept="application/json",
            body=json.dumps(body),
        )
        raw = resp["body"].read().decode("utf-8")
        data = json.loads(raw)
        # Anthropic-on-Bedrock response shape.
        text = ""
        for block in data.get("content") or []:
            if block.get("type") == "text":
                text += block.get("text", "")
        return _parse_translation_json(text, fallback_keys=names)


# ---------------- helpers ----------------

def _looks_spanish(s: str) -> bool:
    return bool(_SPANISH_TRIGGERS.search(s))


def _hash(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


_SYSTEM_INSTRUCTION = (
    "You are a professional translator producing English versions of "
    "school-assignment titles for parents whose first language is "
    "English. Translate ONLY from Spanish. Keep proper nouns and "
    "numerals as-is. If a string is already English, return it "
    "unchanged. Be terse — match the brevity of an assignment title. "
    "Never add explanations or quotation marks."
)


def _build_translation_prompt(names: list[str]) -> str:
    """
    Build a single-turn user prompt that asks for a JSON object map.
    JSON-mode keeps parsing trivial and avoids prose noise.
    """
    indexed = "\n".join(f"  {i + 1}. {n}" for i, n in enumerate(names))
    return (
        f"{_SYSTEM_INSTRUCTION}\n\n"
        "Translate each of the following assignment titles from Spanish "
        "to English. Return ONLY a single JSON object whose keys are "
        "the integer indices (as strings) and whose values are the "
        "English translations. Do not include the original Spanish "
        "in the values. Example output: "
        '{"1": "...", "2": "..."}'
        "\n\nTITLES:\n"
        f"{indexed}\n"
    )


_JSON_OBJECT_RE = re.compile(r"\{[^{}]*\}", re.DOTALL)


def _parse_translation_json(text: str, fallback_keys: list[str]) -> dict[str, str]:
    """
    Pull the first JSON object out of `text` and convert its
    {"1": "translation", ...} shape into {original_name: translation}
    using the original `fallback_keys` order.
    """
    match = _JSON_OBJECT_RE.search(text)
    if not match:
        log.warning("Bedrock returned no JSON object: %r", text[:200])
        return {n: n for n in fallback_keys}
    try:
        parsed = json.loads(match.group(0))
    except json.JSONDecodeError as e:
        log.warning("Could not parse Bedrock JSON (%s): %r", e, match.group(0)[:200])
        return {n: n for n in fallback_keys}

    out: dict[str, str] = {}
    for i, original in enumerate(fallback_keys, start=1):
        translated = parsed.get(str(i)) or parsed.get(i)
        if isinstance(translated, str) and translated.strip():
            out[original] = translated.strip()
        else:
            out[original] = original
    return out
