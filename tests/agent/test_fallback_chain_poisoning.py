"""Fallback-chain poisoning regressions (live incident 2026-12-07: a Claude subscription hit 100% mid chat and
EVERY fallback entry failed, although nvidia/kilocode/openrouter entries answered fine when called directly).

Root causes pinned here:
1. Unorouter 403 ``consent_required`` was classified ``auth`` ("Authentication failed") instead of a
   wait-and-move-on rate limit.
2. A 429/404 on ONE model benched the provider's whole credential for an hour, so every other model of that
   provider was skipped by the fallback walk ("credential pool is exhausted (every entry in cooldown)").
3. A DEAD-only pool (stale mark from an old bad key) had no recovery time and was skipped forever.
"""

from __future__ import annotations

import json
import time

import httpx
import openai
import pytest


def _err(status: int, body: dict, cls):
    resp = httpx.Response(status, request=httpx.Request("POST", "https://x.example/v1/chat/completions"), json=body)
    return cls(body["error"]["message"], response=resp, body=body)


CONSENT = {"error": {"code": "consent_required", "message": (
    "glm-5.3:free needs your consent for cfp (United States). Grant all missing providers once at "
    "https://unorouter.com/consents. It covers every model they serve.")}}


def test_consent_required_403_is_a_wait_not_an_auth_failure():
    from agent.error_classifier import FailoverReason, classify_api_error

    c = classify_api_error(_err(403, CONSENT, openai.PermissionDeniedError), provider="unorouter", model="glm-5.3:free")
    assert c.reason is FailoverReason.rate_limit
    assert c.should_fallback is True
    assert c.retryable is False, "consent is deterministic: no retry, move on immediately"
    assert c.should_rotate_credential is False, "the key is healthy: never bench it"


def test_real_bad_key_401_still_classifies_as_auth():
    from agent.error_classifier import FailoverReason, classify_api_error

    body = {"error": {"message": "Invalid API key"}}
    c = classify_api_error(_err(401, body, openai.AuthenticationError), provider="unorouter", model="m")
    assert c.reason is FailoverReason.auth


def _pool(tmp_path, monkeypatch, provider: str, entries: list[dict]):
    home = tmp_path / "hermes"
    home.mkdir(parents=True, exist_ok=True)
    (home / "auth.json").write_text(json.dumps({"version": 1, "credential_pool": {provider: entries}}), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    for var in ("NVIDIA_API_KEY", "OPENROUTER_API_KEY", "KILOCODE_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    from agent.credential_pool import load_pool

    return load_pool(provider)


def _entry(**kw) -> dict:
    base = {"id": "c1", "label": "c1", "auth_type": "api_key", "priority": 0, "source": "manual",
            "access_token": "k" * 40, "base_url": "https://integrate.api.nvidia.com/v1"}
    base.update(kw)
    return base


@pytest.mark.parametrize("provider,status,reason", [
    ("nvidia", 429, "rate_limit"), ("openrouter", 404, "model_not_found"),
    ("kilocode", 404, "model_not_found"), ("gemini", 429, "rate_limit"),
])
def test_one_models_failure_benches_that_model_only(tmp_path, monkeypatch, provider, status, reason):
    pool = _pool(tmp_path, monkeypatch, provider, [_entry()])
    pool.mark_exhausted_and_rotate(status_code=status, model="model-A", failure_reason=reason)
    assert not pool.has_available(model="model-A")
    assert pool.has_available(model="model-B"), "sibling models of the same provider must stay usable"


def test_billing_429_still_benches_the_whole_key(tmp_path, monkeypatch):
    pool = _pool(tmp_path, monkeypatch, "openrouter", [_entry(), _entry(id="c2", label="c2", access_token="j" * 40)])
    pool.mark_exhausted_and_rotate(status_code=429, model="model-A", failure_reason="billing")
    # the failed key is benched for every model (not just model-A)
    assert pool.has_available(model="model-B") is True  # the second credential remains
    assert sum(1 for e in pool.entries() if e.last_status == "exhausted") >= 1


def test_stale_dead_env_api_key_is_retried_after_the_normal_bench(tmp_path, monkeypatch):
    stale = _entry(source="env:KILOCODE_API_KEY", last_status="dead", last_status_at=time.time() - 3 * 24 * 3600,
                   last_error_code=401)
    pool = _pool(tmp_path, monkeypatch, "kilocode", [stale])
    assert pool.has_available(model="any/model:free")


def test_fresh_dead_mark_is_not_retried_immediately(tmp_path, monkeypatch):
    fresh = _entry(source="env:KILOCODE_API_KEY", last_status="dead", last_status_at=time.time() - 60, last_error_code=401)
    pool = _pool(tmp_path, monkeypatch, "kilocode", [fresh])
    assert not pool.has_available(model="any/model:free")


def test_fallback_walk_does_not_skip_a_pool_with_no_recovery_time(tmp_path, monkeypatch):
    """DEAD-only pool => next_available_at() is None => the old code skipped the candidate forever."""
    from types import SimpleNamespace

    from agent.chat_completion_helpers import _candidate_pool_exhausted

    _pool(tmp_path, monkeypatch, "kilocode", [_entry(source="manual", last_status="dead", last_status_at=time.time() - 60)])
    agent = SimpleNamespace(_credential_pool=None)
    assert _candidate_pool_exhausted(agent, "kilocode", "any/model:free") is False


def test_fallback_walk_still_skips_a_pool_with_a_long_known_cooldown(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agent.chat_completion_helpers import _candidate_pool_exhausted

    e = _entry(source="manual", last_status="exhausted", last_status_at=time.time(), last_error_code=402,
               failure_reason="billing")
    _pool(tmp_path, monkeypatch, "openrouter", [e])
    assert _candidate_pool_exhausted(SimpleNamespace(_credential_pool=None), "openrouter", "m") is True
