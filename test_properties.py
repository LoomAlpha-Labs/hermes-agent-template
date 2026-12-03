"""Property tests: each past bug fix restated as an invariant Hypothesis attacks.

Isolation: every filesystem write goes to a per-example temp dir; module-level
paths (HERMES_HOME, PAIRING_DIR) are patched, never the live /data/.hermes.
"""
import json
import os
import string
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import yaml
from hypothesis import HealthCheck, assume, given, settings, strategies as st
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent / "scripts"))
import bookmark_worker  # noqa: E402
import request_redeploy  # noqa: E402
import runtime_readiness  # noqa: E402
import server  # noqa: E402
import spend_meter  # noqa: E402

CLIENT = TestClient(server.app)
SETTINGS = settings(max_examples=300, deadline=None,
                    suppress_health_check=[HealthCheck.function_scoped_fixture])

json_leaf = st.one_of(st.none(), st.booleans(), st.integers(), st.floats(allow_nan=False, allow_infinity=False),
                      st.text(max_size=20))
json_val = st.recursive(json_leaf, lambda c: st.one_of(st.lists(c, max_size=4),
                        st.dictionaries(st.text(max_size=10), c, max_size=4)), max_leaves=12)
MANAGED = {"model", "terminal", "agent", "data_dir", "custom_providers"}
yaml_key = st.text(string.ascii_lowercase + "_", min_size=1, max_size=12).filter(lambda k: k not in MANAGED)


# ── 75e8217: boot config write must preserve user keys (mcp_servers wipe) ──────
@SETTINGS
@given(user=st.dictionaries(yaml_key, json_val, max_size=6),
       provider=st.sampled_from(["xai-oauth", "qwen-oauth", "custom:venice"]),
       env=st.fixed_dictionaries({"LLM_MODEL": st.text(string.ascii_letters + "-/.", max_size=20)}))
def test_config_write_preserves_user_keys_and_is_idempotent(user, provider, env):
    with tempfile.TemporaryDirectory() as home, patch.object(server, "HERMES_HOME", home):
        cfg = Path(home) / "config.yaml"
        cfg.write_text(yaml.safe_dump({**user, "model": {"provider": provider}}))
        server.write_config_yaml(env)
        first = yaml.safe_load(cfg.read_text())
        for k, v in user.items():
            assert first[k] == v, f"user key {k!r} changed"
        assert first["model"]["default"] == env["LLM_MODEL"]
        assert first["model"]["provider"] == provider  # no API key → OAuth choice kept
        assert first["data_dir"] == home
        server.write_config_yaml(env)
        assert yaml.safe_load(cfg.read_text()) == first  # boot twice == boot once


@SETTINGS
@given(garbage=st.text(max_size=200))
def test_config_write_survives_unparseable_existing_file(garbage):
    with tempfile.TemporaryDirectory() as home, patch.object(server, "HERMES_HOME", home):
        (Path(home) / "config.yaml").write_text(garbage)
        server.write_config_yaml({"LLM_MODEL": "m"})
        assert yaml.safe_load((Path(home) / "config.yaml").read_text())["model"]["default"] == "m"


# ── ad2c6bf / 08ec508: pairing endpoints reject malformed shapes, never 500 ────
@SETTINGS
@given(body=json_val, endpoint=st.sampled_from(["approve", "deny", "revoke"]))
def test_pairing_endpoints_never_crash_or_escape(body, endpoint):
    with tempfile.TemporaryDirectory() as home:
        pdir = Path(home) / "pairing"
        # No `with TestClient` — that runs lifespan, which auto-starts the gateway.
        with patch.object(server, "PAIRING_DIR", pdir):
            r = CLIENT.post("/setup/api/pairing/" + endpoint, json=body,
                       headers={"Cookie": f"{server.COOKIE_NAME}={server._make_auth_token()}"})
        assert r.status_code < 500, (body, r.status_code, r.text)
        for p in Path(home).rglob("*"):
            assert p == pdir or p.parent == pdir, f"write outside pairing dir: {p}"


# ── open-redirect guard ───────────────────────────────────────────────────────
@SETTINGS
@given(value=st.text(max_size=60) | st.from_regex(r"[/\\]{1,3}[a-z.:@]{0,20}", fullmatch=True))
def test_safe_return_to_only_yields_same_origin_paths(value):
    out = server._safe_return_to(value)
    assert out in ("/", value)
    from urllib.parse import urlparse
    p = urlparse(out)
    assert out.startswith("/") and not out.startswith("//") and "\\" not in out
    assert not p.scheme and not p.netloc
    assert all(32 <= ord(ch) != 127 for ch in out)


# ── auth cookie ───────────────────────────────────────────────────────────────
@SETTINGS
@given(token=st.text(max_size=120))
def test_forged_tokens_never_verify(token):
    assume(token != server._make_auth_token())
    assert server._verify_auth_token(token) is False


# ── mask/unmask: masked UI round-trip must never clobber stored secrets ───────
secret_keys = sorted(server.SECRET_KEYS)

@SETTINGS
@given(data=st.dictionaries(st.sampled_from(secret_keys or ["X"]), st.text(min_size=1, max_size=40), max_size=5))
def test_unmask_of_mask_restores_secrets(data):
    assert server.unmask(server.mask(data), data) == data
    for k, v in server.mask(data).items():
        assert v.endswith("***") and data[k] not in (v,) or len(data[k]) <= 8


# ── .env round-trip ───────────────────────────────────────────────────────────
env_key = st.from_regex(r"[A-Z][A-Z0-9_]{0,15}", fullmatch=True)
env_val = st.text(st.characters(blacklist_categories=("Cc", "Cs", "Zl", "Zp")), min_size=1, max_size=30)

def _canonical(v):  # .env format is lossy here by design: outer space/quotes trimmed
    v = v.strip()
    return v[1:-1] if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'" else v

@SETTINGS
@given(data=st.dictionaries(env_key, env_val, max_size=6))
def test_env_write_read_roundtrip(data):
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / ".env"
        server.write_env(p, data)
        expect = {k: v for k, v in data.items() if v}
        assert server.read_env(p) == {k: _canonical(v) for k, v in expect.items()}
        once = {k: v for k, v in server.read_env(p).items() if v}
        server.write_env(p, once)  # fixed point after one normalization
        assert server.read_env(p) == once


# Found by the roundtrip property: a newline in a value injected a 2nd variable.
@SETTINGS
@given(data=st.dictionaries(st.text(max_size=12), st.text(max_size=30), max_size=5))
def test_env_write_cannot_inject_variables(data):
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / ".env"
        try:
            server.write_env(p, data)
        except ValueError:
            assert not p.exists()  # refused before touching the file
            return
        assert set(server.read_env(p)) <= set(data)


@SETTINGS
@given(vars_=json_val)
def test_config_put_rejects_bad_shapes_without_writing(vars_):
    with tempfile.TemporaryDirectory() as home:
        env = Path(home) / ".env"
        env.write_text("KEEP=1\n")
        with patch.object(server, "ENV_FILE", env), patch.object(server, "HERMES_HOME", home):
            r = CLIENT.put("/setup/api/config", json={"vars": vars_},
                           headers={"Cookie": f"{server.COOKIE_NAME}={server._make_auth_token()}"})
        assert r.status_code < 500, r.text
        if r.status_code == 400:
            assert env.read_text() == "KEEP=1\n"
        assert "\n" not in "".join(server.read_env(env).values())


# ── d0e3828: readiness tolerates exactly one dashboard zombie ─────────────────
@SETTINGS
@given(total=st.integers(0, 50), dash=st.integers(0, 50))
def test_zombie_allowance_is_exact(total, dash):
    assume(dash <= total)
    ok = runtime_readiness._zombies_ok({"zombies": total, "dashboard_zombies": dash})
    assert ok == (total == dash and dash <= runtime_readiness.DASHBOARD_ZOMBIE_ALLOWANCE)


# ── capital dashboard ETag ────────────────────────────────────────────────────
etag = st.from_regex(r'"[0-9a-f]{1,16}"', fullmatch=True)

@SETTINGS
@given(tag=etag, others=st.lists(etag, max_size=4), weak=st.booleans())
def test_etag_match_finds_tag_in_any_list_position(tag, others, weak):
    header = ", ".join(others + [("W/" if weak else "") + tag])
    assert server._etag_matches(header, tag)
    assume(tag not in others)
    assert not server._etag_matches(", ".join(others), tag)


# ── spend meter: balance deltas conserve money ────────────────────────────────
@SETTINGS
@given(snaps=st.lists(st.tuples(st.floats(0, 1e6), st.floats(0, 1e4)), max_size=20, unique_by=lambda s: s[0]))
def test_balance_spend_conserves(snaps):
    snaps = sorted(snaps)
    r = spend_meter.balance_spend(snaps, 0, 1e6)
    if len(snaps) < 2:
        assert r["spent"] is None
        return
    assert r["spent"] >= 0 and r["topups"] >= 0
    assert abs((r["topups"] - r["spent"]) - (snaps[-1][1] - snaps[0][1])) < 1e-6


@SETTINGS
@given(lines=st.lists(st.text(max_size=40) | json_val.map(json.dumps), max_size=10))
def test_snapshot_loader_never_raises_and_sorted(lines):
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "s.jsonl"
        p.write_text("\n".join(lines))
        out = spend_meter.load_snapshots(p)
        assert out == sorted(out)


# ── bookmark worker: generated-state conflict parser fails closed ─────────────
@SETTINGS
@given(payload=st.text(max_size=80) | json_val.map(json.dumps))
def test_json_candidate_never_raises(payload):
    r = bookmark_worker._json_candidate(payload, ("updated_at",))
    assert r is None or (isinstance(r[0], float) and isinstance(r[1], dict))


tweet = st.fixed_dictionaries({"id": st.text(string.digits, min_size=1, max_size=5),
                               "text": st.text(max_size=60),
                               "author": st.fixed_dictionaries({"username": st.text(max_size=10)})})

@SETTINGS
@given(tweets=st.lists(tweet, max_size=6))
def test_delta_events_only_from_deltaone(tweets):
    ids = {t["id"] for t in tweets if t["author"]["username"].casefold() == "deltaone"}
    for m in bookmark_worker.delta_event_tweets(tweets):
        assert m["id"] in ids


# ── 72aee05: deploy receipts must name a full SHA ─────────────────────────────
@SETTINGS
@given(value=st.text(max_size=45) | st.from_regex(r"\s*[0-9a-fA-F]{38,42}\s*", fullmatch=True))
def test_require_sha_accepts_only_full_lowercase_hex(value):
    import re
    good = re.fullmatch(r"[0-9a-f]{40}", value.strip())
    try:
        assert request_redeploy._require_sha(value, "x") == value.strip() and good
    except ValueError:
        assert not good
