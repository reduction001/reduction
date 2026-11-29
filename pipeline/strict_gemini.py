import json
import os
import random
import time
import urllib.error
import urllib.parse

RETRY_DELAYS = (8, 25)      # seconds before 2nd and 3rd attempt on the same model
SKIP_SECONDS = 600          # skip a model this long after it exhausts capacity retries
BUDGET_SECONDS = int(os.environ.get("GEMINI_TIME_BUDGET", "840"))
CAPACITY_CODES = (500, 502, 503, 504)
FALLBACK_CODES = (400, 404, 429) + CAPACITY_CODES

_STATE = {"started": None, "skipped": {}, "usage": []}

class FallbackError(Exception):
    def __init__(self, message, capacity=False):
        super().__init__(message)
        self.capacity = capacity

def schema_for(material):
    string = {"type": "STRING"}
    strings = {"type": "ARRAY", "items": string}
    if "items" in material:
        properties = {"index": {"type": "INTEGER"}, "pass": {"type": "BOOLEAN"}, "reason": string}
        item = {"type": "OBJECT", "properties": properties, "required": list(properties)}
        return "verdicts", {"type": "OBJECT", "properties": {
            "verdicts": {"type": "ARRAY", "items": item}}, "required": ["verdicts"]}
    check_properties = {"claim": string, "source_id": string, "quote": string}
    properties = {"headline": string, "summary": string, "why_it_matters": string,
        "category": {"type": "STRING", "enum": ["industry", "marketing"]},
        "companies": strings, "topics": strings, "source_ids": strings,
        "score": {"type": "INTEGER"}, "evidence_checks": {"type": "ARRAY", "items": {
            "type": "OBJECT", "properties": check_properties, "required": list(check_properties)}}}
    item = {"type": "OBJECT", "properties": properties, "required": list(properties)}
    return "stories", {"type": "OBJECT", "properties": {
        "stories": {"type": "ARRAY", "items": item}}, "required": ["stories"]}

def parse_output(text, expected_key):
    value = json.loads(text)
    if isinstance(value, list): value = {expected_key: value}
    if not isinstance(value, dict) or expected_key not in value:
        shape = list(value.keys()) if isinstance(value, dict) else type(value).__name__
        raise ValueError("Gemini response missing '" + expected_key + "'; shape: " + str(shape))
    items = value[expected_key]
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ValueError("Gemini '" + expected_key + "' must be an array of objects")
    return {expected_key: items}

def model_list():
    raw = os.environ.get("GEMINI_MODELS") or os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash-lite"
    models = [m.strip() for m in raw.split(",") if m.strip()]
    return models or ["gemini-3.5-flash-lite"]

def make_generator(legacy):
    def check_budget():
        if _STATE["started"] is None: _STATE["started"] = time.monotonic()
        if time.monotonic() - _STATE["started"] > BUDGET_SECONDS:
            raise ValueError("Gemini time budget of " + str(BUDGET_SECONDS) + "s exhausted across all models")

    def save_usage():
        try: legacy.write_json(legacy.REPORT / "model-usage.json", _STATE["usage"])
        except Exception: pass

    def call_model(model, key, system, material, expected, schema, max_tokens, notes):
        # maxOutputTokens includes hidden thinking tokens, so leave generous headroom.
        config = {"responseMimeType": "application/json", "responseSchema": schema,
                  "maxOutputTokens": min(32768, max(16384, max_tokens * 3))}
        if "lite" not in model.lower():
            config["thinkingConfig"] = {"thinkingLevel": "low"}
        payload = {"systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"parts": [{"text": json.dumps(material, ensure_ascii=False)}]}],
            "generationConfig": config}
        url = "https://generativelanguage.googleapis.com/v1beta/models/" + urllib.parse.quote(model, safe="") + ":generateContent"
        attempt = 0
        while True:
            check_budget()
            try:
                raw = legacy.fetch(url, json.dumps(payload).encode(), {
                    "Content-Type": "application/json", "x-goog-api-key": key})
                try:
                    envelope = json.loads(raw)
                    if not isinstance(envelope, dict): raise ValueError("Invalid Gemini API envelope")
                    candidates = envelope.get("candidates", [])
                    if not candidates or not isinstance(candidates[0], dict):
                        raise ValueError("Gemini returned no candidate; check safety or quota response")
                    candidate = candidates[0]
                    if candidate.get("finishReason") != "STOP":
                        usage = envelope.get("usageMetadata", {})
                        raise ValueError("Gemini response incomplete: " + str(candidate.get("finishReason"))
                            + " (thoughts=" + str(usage.get("thoughtsTokenCount")) + ", output="
                            + str(usage.get("candidatesTokenCount")) + ", limit=" + str(config["maxOutputTokens"]) + ")")
                    text = "".join(part.get("text", "") for part in candidate.get("content", {}).get("parts", [])
                                   if isinstance(part, dict) and not part.get("thought", False))
                    return parse_output(text, expected)
                except ValueError as error:
                    raise FallbackError(str(error)) from None
            except urllib.error.HTTPError as error:
                detail = error.read().decode(errors="replace").replace(key, "[REDACTED]")[:300]
                if error.code == 400 and "thinking" in detail.lower() and "thinkingConfig" in config:
                    config.pop("thinkingConfig"); notes.append("retried without thinkingConfig"); continue
                if error.code in CAPACITY_CODES and attempt < len(RETRY_DELAYS):
                    time.sleep(RETRY_DELAYS[attempt] + random.uniform(0, 4)); attempt += 1; continue
                if error.code in FALLBACK_CODES:
                    raise FallbackError("HTTP " + str(error.code) + ": " + " ".join(detail.split())[:160],
                                        capacity=error.code in CAPACITY_CODES) from None
                raise ValueError("Gemini HTTP " + str(error.code) + ": " + detail) from None
            except (TimeoutError, urllib.error.URLError):
                if attempt < len(RETRY_DELAYS):
                    time.sleep(RETRY_DELAYS[attempt] + random.uniform(0, 4)); attempt += 1; continue
                raise FallbackError("timeout or network error", capacity=True) from None

    def generate(system, material, max_tokens=8500):
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not key: raise ValueError("Missing GEMINI_API_KEY")
        expected, schema = schema_for(material)
        entry = {"call": len(_STATE["usage"]) + 1, "stage": expected, "tried": []}
        _STATE["usage"].append(entry)
        for model in model_list():
            skip_until = _STATE["skipped"].get(model, 0)
            if skip_until > time.monotonic():
                entry["tried"].append({"model": model, "result": "skipped (recent capacity failure)"})
                continue
            notes = []
            try:
                result = call_model(model, key, system, material, expected, schema, max_tokens, notes)
            except FallbackError as error:
                if error.capacity: _STATE["skipped"][model] = time.monotonic() + SKIP_SECONDS
                entry["tried"].append({"model": model, "result": "failed: " + str(error)[:200], "notes": notes})
                print("Gemini model", model, "failed for", expected, "-", str(error)[:120])
                continue
            entry["tried"].append({"model": model, "result": "ok", "notes": notes})
            entry["used"] = model
            print("Gemini call", entry["call"], "(" + expected + ") used model", model)
            legacy.write_json(legacy.REPORT / ("gemini-" + expected + "-shape.json"),
                {"expected_key": expected, "item_count": len(result[expected]), "schema_enforced": True, "model": model})
            save_usage()
            return result
        save_usage()
        raise ValueError("All Gemini models failed for " + expected + ": " + "; ".join(
            t["model"] + " " + t["result"] for t in entry["tried"]))
    return generate
