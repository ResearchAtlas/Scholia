# Carried over from AI Advisory Board, backend/openrouter_client.py at commit
# b5d687820e88c10de25a9a2343d3cc478e497524, adapted for Scholia: one catalog per
# configured provider (several can be configured at once) instead of the legacy
# configuration's single provider; the HTTP client, the outbound gate's, is passed in;
# no curated registry, so a model's facts come from its provider's listing alone; and
# failures are logged without their URL, body or exception text.
"""Discover a provider's models: `/models`, and OpenRouter's zero-retention endpoints.

Catalogs are cached per provider, base URL and key for an hour, with a 30-second
cooldown between refreshes. `get_model_metadata` reads the cache only, so a
generation path never waits on the network for it. Credentials go only to the
configured base URL, and provider-supplied links are never followed.
"""

import asyncio
import hashlib
import logging
import math
import time
import weakref
import zlib

import httpx

from backend import whole_json as json
from backend.openrouter import classify_error

log = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 3600
REFRESH_COOLDOWN_SECONDS = 30
MAX_CATALOG_BYTES = 8 * 1024 * 1024
MAX_CATALOG_MODELS = 10000
CATALOG_SECONDS = 20
GIVE_UP_AGAIN_SECONDS = 1  # a given-up refresh still running is cancelled again this often (Scholia)
# OpenRouter compresses requests by default on endpoints whose window is this or smaller (its
# context-compression plugin), so a Private request never reaches one (slice 1 section 6.4).
COMPRESSION_WINDOW = 8192

_caches: dict[tuple, dict] = {}
_listings: dict[tuple, tuple] = {}  # (provider, base URL, model) -> (when read, its endpoints)
_generation = 0  # bumped by clear_cache(); a snapshot taken before it lists nothing (Scholia)
_given_up = weakref.WeakSet()  # refreshes whose starter was cancelled: they read and send nothing more (Scholia)


def generation():
    """The cache's generation, to read with a provider and key snapshot (see models)."""
    return _generation


def _scope(provider, key):
    # Credentials affect account-scoped catalogs. Never expose this digest.
    return (provider.name, provider.base_url, hashlib.sha256((key or "").encode()).digest())


def _cache_state(provider, key):
    scope = _scope(provider, key)
    state = _caches.get(scope)
    if state is None:
        # A provider's earlier scope (another key or URL) is dropped.
        for old in [s for s in _caches if s[0] == provider.name]:
            del _caches[old]
        state = _caches[scope] = {"models": None, "last_fetched": 0, "last_attempt": 0, "task": None, "error": None}
    return state


async def _bounded(response, limit):
    """A response's body, decoded here (gzip or none, nothing else) and counted as decoded bytes, given
    up (ValueError) once it would pass limit, so a small compressed body that expands is never held
    whole; a gzip body is one gzip stream read to its end, and anything after its end (another member,
    a tail) is given up as well, as backend/lookup.py reads scholarly answers (Scholia). A refresh
    that was given up reads no further piece, even when a library took its cancellation (Scholia)."""
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    if encoding not in ("identity", "gzip"):
        raise ValueError("unsupported encoding")
    inflate = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
    body = bytearray()
    try:
        async for raw in response.aiter_raw():
            if asyncio.current_task() in _given_up:
                raise asyncio.CancelledError()
            body += inflate.decompress(raw, limit + 1 - len(body)) if inflate else raw
            if len(body) > limit or (inflate and (inflate.unconsumed_tail or inflate.unused_data)):
                raise ValueError("oversized catalog")
        if inflate:
            body += inflate.flush()
            if not inflate.eof:  # cut before its trailer
                raise ValueError("truncated catalog")
    except zlib.error:
        raise ValueError("invalid encoding") from None
    if len(body) > limit:
        raise ValueError("oversized catalog")
    return bytes(body)


async def _fetch_catalog_rows(client, url, id_field, key, current=None):
    """Only send credentials to the configured URL. Never follow provider links. current(), if given, is
    asked before each request: once it is false (the provider or key changed), nothing more is sent (Scholia)."""
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    rows, seen, cursor = [], set(), None
    expected_total = None
    total_bytes = 0
    deadline = time.monotonic() + CATALOG_SECONDS
    try:
        # The whole read, the outbound gate's admission of each page included (Scholia).
        async with asyncio.timeout(CATALOG_SECONDS):
            while True:
                if time.monotonic() > deadline:
                    raise ValueError("catalog deadline")
                if asyncio.current_task() in _given_up:  # though a library took the cancellation
                    raise asyncio.CancelledError()
                if current is not None and not current():
                    return None
                async with client.stream("GET", url, headers={**headers, "Accept-Encoding": "gzip"},
                                         params={"after": cursor} if cursor else None, timeout=10.0) as response:
                    response.raise_for_status()
                    body = await _bounded(response, MAX_CATALOG_BYTES - total_bytes)  # every page's, together
                    total_bytes += len(body)
                    payload = json.loads(body)  # whole_json: half a surrogate pair is the replacement character
                if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
                    raise ValueError("invalid catalog shape")
                page = payload["data"]
                for row in page:
                    if not isinstance(row, dict) or not isinstance(row.get(id_field), str) or not row[id_field].strip():
                        raise ValueError("invalid catalog row")
                    identity = row[id_field]
                    if identity != identity.strip() or len(identity) > 512 or any(ord(c) < 32 for c in identity):
                        raise ValueError("invalid catalog identity")
                    if id_field == "id" and identity in seen:
                        raise ValueError("duplicate model id")
                    seen.add(identity)
                    rows.append(row)
                    if len(rows) > MAX_CATALOG_MODELS:
                        raise ValueError("oversized catalog")
                # Honor same-endpoint cursors; never follow provider-supplied URLs.
                links = payload.get("links", {})
                if not isinstance(links, dict) or links.get("next") is not None:
                    raise ValueError("unsupported pagination links")
                if any(payload.get(k) for k in ("next", "next_page", "next_cursor")):
                    raise ValueError("unsupported pagination")
                for field in ("total", "total_count"):
                    if field in payload:
                        total = payload[field]
                        if type(total) is not int or total < 0 or (expected_total is not None and total != expected_total):
                            raise ValueError("invalid catalog total")
                        expected_total = total
                if expected_total is not None and len(rows) > expected_total:
                    raise ValueError("incomplete catalog")
                if payload.get("has_more", False) is False:
                    if expected_total is not None and expected_total != len(rows):
                        raise ValueError("incomplete catalog")
                    return rows
                if payload.get("has_more") is not True or not page:
                    raise ValueError("invalid pagination")
                next_cursor = payload.get("last_id")
                if next_cursor != page[-1][id_field] or next_cursor == cursor:
                    raise ValueError("invalid pagination cursor")
                cursor = next_cursor
    except Exception as error:  # cancellation propagates
        # No upstream response body, headers, URL query or credential in logs or the UI.
        log.warning("model catalog fetch failed (%s); keeping the previous catalog", classify_error(error))
        return None


def _rate(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) and number >= 0 else None
    except (ValueError, OverflowError):
        return None


def zdr_endpoints(rows):
    """{model id: {"usable": [...], "small": [...]}} from OpenRouter's zero-retention endpoint
    listing: the routing tags of each model's endpoints whose window is larger than
    COMPRESSION_WINDOW, and of its others (window at most that, or unknown). A larger endpoint
    is usable only if no smaller endpoint's tag is the same or is its base slug or variant (a
    base slug such as "deepinfra" matches every "deepinfra/..." variant when routing), so a request
    limited to the usable tags and ignoring the small ones can reach no small endpoint. A model
    with an endpoint whose tag is missing or malformed (one a request could neither name nor
    ignore) has none usable, whatever that endpoint's window."""
    found = {}
    for row in rows:
        tag, window = row.get("tag"), row.get("context_length")
        sizes = found.setdefault(row["model_id"], {"usable": set(), "small": set(), "untagged": False})
        if not isinstance(tag, str) or not tag or tag != tag.strip() or len(tag) > 512 or any(ord(c) < 32 for c in tag):
            sizes["untagged"] = True
        elif type(window) is int and window > COMPRESSION_WINDOW:
            sizes["usable"].add(tag)
        else:
            sizes["small"].add(tag)

    def related(a, b):
        return a == b or a.startswith(b + "/") or b.startswith(a + "/")

    return {model: {"usable": [] if sizes["untagged"] else sorted(
                        tag for tag in sizes["usable"] if not any(related(tag, small) for small in sizes["small"])),
                    "small": sorted(sizes["small"])}
            for model, sizes in found.items()}


def parse_model(raw, provider, supports_zdr=None):
    """A catalog row in Scholia's shape. Prices are USD per million tokens, known only
    for OpenRouter: an OpenAI-compatible /models has no standard currency or unit."""
    raw_pricing = raw.get("pricing") if isinstance(raw.get("pricing"), dict) else {}
    rates = [_rate(raw_pricing.get(k)) if provider.is_openrouter else None for k in ("prompt", "completion")]
    pricing = {k: rate * 1_000_000 if rate is not None and math.isfinite(rate * 1_000_000) else None
               for k, rate in zip(("input", "output"), rates)}
    architecture = raw.get("architecture") if isinstance(raw.get("architecture"), dict) else {}
    parameters = raw.get("supported_parameters")
    parameters = parameters if isinstance(parameters, list) and all(isinstance(p, str) for p in parameters) else None
    modalities = architecture.get("output_modalities")
    text_output = "text" in modalities if isinstance(modalities, list) and modalities else None
    context = raw.get("context_length")
    context = context if type(context) is int and context > 0 else None
    model = {
        "id": raw["id"], "name": raw.get("name") if isinstance(raw.get("name"), str) else raw["id"],
        "context_length": context, "pricing": pricing,
        "pricing_source": "provider" if all(r is not None for r in pricing.values()) else "unknown",
        "supports_zdr": supports_zdr if provider.is_openrouter else False,
        "supported_parameters": parameters, "text_output": text_output,
        "supports_tools": None if parameters is None else "tools" in parameters,
    }
    if provider.is_openrouter and parameters is not None:
        model["supports_reasoning"] = "reasoning" in parameters or "include_reasoning" in parameters
        if model["supports_reasoning"]:
            model["reasoning_extraction"] = "field"
    return model


async def _refresh(client, provider, key, state):
    attempted, state["last_attempt"] = state["last_attempt"], time.time()
    base = provider.base_url.rstrip("/")

    def current():  # its entry is still the cache's: else the key it holds may be an old one
        return _caches.get(_scope(provider, key)) is state
    try:
        raw = await _fetch_catalog_rows(client, f"{base}/models", "id", key, current)
        if raw is None:
            state["error"] = "refresh_failed"
            return
        zdr = None
        if provider.is_openrouter:
            rows = await _fetch_catalog_rows(client, f"{base}/endpoints/zdr", "model_id", key, current)
            zdr = zdr_endpoints(rows) if rows is not None else None
    except asyncio.CancelledError:  # given up, not a failed attempt: the next caller refreshes at once (Scholia)
        state["last_attempt"] = attempted
        raise
    parsed = {}
    for row in raw:
        endpoints = None if zdr is None else zdr.get(row["id"], {"usable": [], "small": []})
        # Zero retention for Private: an endpoint a request can be limited to, above the window
        # where OpenRouter compresses by default.
        parsed[row["id"]] = parse_model(row, provider, None if endpoints is None else bool(endpoints["usable"]))
        if endpoints is not None and provider.is_openrouter:
            parsed[row["id"]]["zdr_endpoints"] = endpoints
    if not current():
        return  # a key or URL change during the await invalidates this generation
    # Zero-retention availability that could not be verified leaves those models unavailable to Private.
    state.update(models=parsed, last_fetched=time.time(),
                 error="zdr_unverified" if provider.is_openrouter and zdr is None else None)


async def models(client, provider, key, *, force=False, generation=None):
    """The provider's models by id, refreshed when stale, or None if never fetched.
    generation, if given, is generation() as read with provider and key: if the cache was
    cleared since (their settings changed), the snapshot is stale and nothing is listed or
    cached from it.
    A refresh runs on the client of the caller that started it. If that caller is cancelled, the
    refresh is given up: cancelled, and cancelled again after each GIVE_UP_AGAIN_SECONDS while it
    still runs, and it has ended before the caller leaves, unless the caller is cancelled again
    meanwhile, which cancels it once more; a caller waiting on it then starts its own (Scholia)."""
    if generation is not None and generation != _generation:
        return None
    scope = _scope(provider, key)
    while True:
        state = _cache_state(provider, key)
        age = time.time() - state["last_fetched"]
        task = state["task"]
        if task is not None and not task.done():
            await asyncio.wait({task})  # another caller's refresh, on that caller's client
            if not task.cancelled():
                task.result()  # an error of the refresh reaches every caller
            elif _caches.get(scope) is state:
                continue  # given up with the caller that started it
        elif ((force or state["error"] or state["models"] is None or age >= CACHE_TTL_SECONDS)
              and time.time() - state["last_attempt"] >= REFRESH_COOLDOWN_SECONDS):
            task = state["task"] = asyncio.create_task(_refresh(client, provider, key, state))
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                # It uses this caller's client, which closes as the caller leaves: it is given up and waited for,
                # whatever it awaits; its error is read whenever it ends.
                _given_up.add(task)
                task.add_done_callback(lambda ended: ended.cancelled() or ended.exception())
                try:
                    while not task.done():
                        task.cancel()  # again after each pause: a library can take one, at whatever it awaits
                        await asyncio.wait({task}, timeout=GIVE_UP_AGAIN_SECONDS)
                finally:
                    task.cancel()  # this caller, cancelled again itself, leaves at once: once more as it goes
                raise
        return state["models"] if _caches.get(scope) is state else None


def catalog_status(provider, key):
    """The catalog's freshness for this provider and key. Read only: it never makes or
    drops a cache entry (Scholia)."""
    state = _caches.get(_scope(provider, key)) or {"last_fetched": 0, "error": None}
    return {"last_fetched": state["last_fetched"] or None,
            "stale": bool(state["error"]) or time.time() - state["last_fetched"] >= CACHE_TTL_SECONDS,
            "error": state["error"]}


def catalog_read(route) -> bool:
    """Whether the route's provider has a catalog read and cached. Never performs network I/O."""
    return any(name == route.provider.name and base_url == route.provider.base_url and state["models"] is not None
               for (name, base_url, _), state in _caches.items())  # an empty catalog read well lists nothing


def get_model_metadata(route, key=None):
    """The cached catalog row for a route's model, or None; with key, only from the catalog
    read with that key. Never performs network I/O."""
    for (name, base_url, digest), state in _caches.items():
        if name == route.provider.name and base_url == route.provider.base_url and state["models"] \
                and (key is None or digest == _scope(route.provider, key)[2]):
            return state["models"].get(route.model)
    return None


def clear_cache():
    global _generation
    _generation += 1
    _caches.clear()
    _listings.clear()


def _endpoint(row):
    """An endpoint row as Scholia reads it, or None when its tag is missing or malformed."""
    tag = row.get("tag") if isinstance(row, dict) else None
    if not isinstance(tag, str) or not tag or tag != tag.strip() or len(tag) > 512 or any(ord(c) < 32 for c in tag):
        return None
    context, cap = row.get("context_length"), row.get("max_completion_tokens")
    parameters = row.get("supported_parameters")
    return {"tag": tag, "context_length": context if type(context) is int and context > 0 else None,
            "max_completion_tokens": cap if type(cap) is int and cap > 0 else None,
            "supported_parameters": parameters if isinstance(parameters, list)
            and all(isinstance(p, str) for p in parameters) else None,
            "pricing": row.get("pricing") if isinstance(row.get("pricing"), dict) else {}}


def forget_endpoints(provider, model):
    """Drop a model's cached endpoint listing, so the next request reads it again."""
    _listings.pop((provider.name, provider.base_url, model), None)


def cached_endpoints(provider, model):
    """The model's endpoint listing as last read, while it is fresh; else None. No network I/O."""
    cached = _listings.get((provider.name, provider.base_url, model))
    return cached[1] if cached is not None and time.time() - cached[0] < CACHE_TTL_SECONDS else None


async def endpoints(client, provider, model):
    """Every endpoint OpenRouter lists for a model (`/models/{model}/endpoints`, public metadata, read
    without the key), cached for an hour; None when it could not be read, or a row's tag could not be
    (a request could reach an endpoint nothing here describes). Scholia: model-route rules 1, 3 and 6
    read what a request can reach from it (backend/reach.py)."""
    scope = (provider.name, provider.base_url, model)
    if (cached := cached_endpoints(provider, model)) is not None:
        return cached
    url = f"{provider.base_url.rstrip('/')}/models/{model}/endpoints"
    generation_read = _generation
    try:
        async with asyncio.timeout(CATALOG_SECONDS):
            async with client.stream("GET", url, headers={"Accept-Encoding": "gzip"}, timeout=10.0) as response:
                response.raise_for_status()
                payload = json.loads(await _bounded(response, MAX_CATALOG_BYTES))
        data = payload.get("data") if isinstance(payload, dict) else None
        rows = data.get("endpoints") if isinstance(data, dict) else None
        if not isinstance(rows, list) or len(rows) > MAX_CATALOG_MODELS:
            raise ValueError("invalid endpoint listing")
        found = [_endpoint(row) for row in rows]
        if None in found:
            raise ValueError("invalid endpoint row")
    except Exception as error:  # cancellation propagates
        log.warning("endpoint listing fetch failed (%s)", classify_error(error))
        return None
    if generation_read == _generation:  # settings changed meanwhile: not cached
        _listings[scope] = (time.time(), found)
    return found


async def check_connectivity(client, provider, key):
    """Two-stage probe: an unauthenticated GET /models proves reachability; with a
    key, OpenRouter's GET /key checks it (401 or 403 means a bad key). Credit
    exhaustion is not detectable here; it surfaces at chat time. Never a paid call.
    """
    result = {"reachable": False, "key_valid": None, "error_kind": None}
    base = provider.base_url.rstrip("/")
    try:
        await client.get(f"{base}/models", timeout=httpx.Timeout(10.0, connect=8.0))
        result["reachable"] = True  # any HTTP response proves the path works
    except Exception as error:  # cancellation propagates
        result["error_kind"] = classify_error(error)
        log.warning("provider %s is not reachable (%s)", provider.name, result["error_kind"])
        return result
    if not key or not provider.is_openrouter:
        return result  # an OpenAI-compatible endpoint has no standard key check
    try:
        response = await client.get(f"{base}/key", headers={"Authorization": f"Bearer {key}"},
                                    timeout=httpx.Timeout(10.0, connect=8.0))
        if response.status_code in (401, 403):
            result.update(key_valid=False, error_kind="auth")
        elif response.is_success:
            result["key_valid"] = True
        else:
            result["error_kind"] = "other"
    except Exception as error:  # cancellation propagates
        result["error_kind"] = classify_error(error)
    return result
