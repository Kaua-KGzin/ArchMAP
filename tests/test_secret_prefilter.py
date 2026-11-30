"""The literal prefilter in ``scan_text`` must never hide a match."""

from __future__ import annotations

from archmap.core.audit.secrets import _REQUIRED_LITERALS, SECRET_RULES, scan_text

# One real-looking match per rule (synthetic values).
SAMPLES = {
    "private-key": "-----BEGIN OPENSSH PRIVATE KEY-----",
    "aws-access-key": "AKIAIOSFODNN7EXAMPLE",
    "github-token": "ghp_" + "a1B2" * 9,
    "github-pat": "github_pat_" + "A1b2C3d4_" * 7,
    "gitlab-token": "glpat-" + "x1Y2z3W4v5U6t7S8r9Q0",
    "slack-token": "xoxb-1234567890-abcdefghij",
    "slack-webhook": "https://hooks.slack.com/services/T000/B000/" + "X" * 24,
    "stripe-key": "sk_live_" + "4eC39HqLyjWDarjtT1zdp7dc",
    "google-api-key": "AIza" + "SyD" + "x" * 32,
    "anthropic-key": "sk-ant-" + "api03-" + "a" * 30,
    "openai-key": "sk-proj-" + "Ab1" * 12,
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.c2lnbmF0dXJlX3ZhbHVl",
    "url-credentials": "postgres://deploy:Zq8vR3kLp@db.internal.example:5432/app",
}


def test_every_rule_has_a_sample_and_a_literal() -> None:
    ids = {rule["id"] for rule in SECRET_RULES}
    assert ids == set(SAMPLES) == set(_REQUIRED_LITERALS)


def test_samples_match_and_contain_their_literal() -> None:
    for rule in SECRET_RULES:
        sample = SAMPLES[rule["id"]]
        found = rule["pattern"].search(sample)
        assert found, rule["id"]
        assert any(lit in found.group(0) for lit in _REQUIRED_LITERALS[rule["id"]]), rule["id"]
        line = f"x = '{sample}'\n"
        assert any(m["rule"] == rule["id"] for m in scan_text(line)), rule["id"]
