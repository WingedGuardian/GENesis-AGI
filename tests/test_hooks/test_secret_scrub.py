"""Unit tests for scripts/hooks/secret_scrub.py — the stdlib secret scrubber.

The scrubber protects hook-captured telemetry (session observations, audit
trails) from persisting secrets, so these lock in BOTH directions: real secret
shapes are redacted, and benign look-alikes are left intact (over-redaction in
telemetry is cheap, but redacting normal env vars / paths would gut the notes).
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "hooks"))
import secret_scrub as s  # noqa: E402

R = "[REDACTED]"


# ── scrub: real secrets redacted ─────────────────────────────────────────


class TestScrubRedacts:
    def test_github_pat(self):
        assert R in s.scrub("token=ghp_" + "a" * 36)

    def test_openai_key(self):
        assert R in s.scrub("key sk-" + "b" * 30)

    def test_aws_akia(self):
        assert R in s.scrub("AKIA" + "A" * 16)

    def test_google_key(self):
        assert R in s.scrub("AIza" + "c" * 35)

    def test_slack_token(self):
        assert R in s.scrub("xoxb-" + "1" * 25)

    def test_labeled_api_key(self):
        out = s.scrub("api_key: " + "Z" * 20)
        assert R in out and "api_key" in out.lower()

    def test_password_value(self):
        out = s.scrub("password: hunter2secret")
        assert R in out and "hunter2secret" not in out

    def test_passphrase(self):
        assert "correcthorse" not in s.scrub("passphrase = correcthorsebattery")

    def test_env_secret_assignment(self):
        out = s.scrub("export API_KEY=sk-" + "d" * 25)
        assert R in out and "API_KEY" in out

    def test_env_various_secret_keys(self):
        for key in ("AWS_SECRET_ACCESS_KEY", "DB_PASSWORD", "AUTH_TOKEN", "MY_API_SECRET"):
            out = s.scrub(f"{key}=verysecretvalue123")
            assert R in out, f"{key} not redacted"

    def test_token_survives_surrounding_text(self):
        out = s.scrub("before ghp_" + "a" * 36 + " after")
        assert "before" in out and "after" in out and R in out


# ── scrub: benign look-alikes preserved ──────────────────────────────────


class TestScrubPreserves:
    def test_pythonpath(self):
        assert s.scrub("PYTHONPATH=/home/x/src") == "PYTHONPATH=/home/x/src"

    def test_editor_env(self):
        assert s.scrub("EDITOR=/usr/bin/vim") == "EDITOR=/usr/bin/vim"

    def test_ssh_userhost_kept(self):
        # ssh target is a connection detail, not a secret — the hook needs it.
        assert s.scrub("ssh deploy@192.0.2.10") == "ssh deploy@192.0.2.10"

    def test_plain_prose(self):
        txt = "Refactored the retrieval pipeline and fixed the reranker."
        assert s.scrub(txt) == txt

    def test_empty(self):
        assert s.scrub("") == ""


# ── is_secret_path ───────────────────────────────────────────────────────


class TestIsSecretPath:
    def test_dotenv(self):
        assert s.is_secret_path("/app/.env")

    def test_secrets_env(self):
        assert s.is_secret_path("/home/u/.genesis/secrets.env")

    def test_pem(self):
        assert s.is_secret_path("/certs/server.pem")

    def test_ssh_key(self):
        assert s.is_secret_path("/home/u/.ssh/id_ed25519")

    def test_credentials_json(self):
        assert s.is_secret_path("/x/credentials.json")

    def test_name_contains_secret(self):
        assert s.is_secret_path("/x/my_secret_notes.txt")

    def test_python_file_not_secret(self):
        assert not s.is_secret_path("/x/module.py")

    def test_env_example_not_secret(self):
        assert not s.is_secret_path("/x/.env.example")
        assert not s.is_secret_path("/x/secrets.env.sample")

    def test_empty_not_secret(self):
        assert not s.is_secret_path("")


# ── command_touches_secret ───────────────────────────────────────────────


class TestCommandTouchesSecret:
    def test_cat_secrets(self):
        assert s.command_touches_secret("cat ~/.genesis/secrets.env")

    def test_source_dotenv(self):
        assert s.command_touches_secret("source .env && run")

    def test_read_pem(self):
        assert s.command_touches_secret("openssl x509 -in /certs/key.pem")

    def test_plain_ls_not(self):
        assert not s.command_touches_secret("ls -la /home")

    def test_git_status_not(self):
        assert not s.command_touches_secret("git status --short")


# ── Round-2: gaps the adversarial review found ───────────────────────────


class TestReviewFixes:
    def test_aws_credentials_file_and_command_agree(self):
        # S1: the file check and the command check must not diverge.
        assert s.is_secret_path("/home/u/.aws/credentials")
        assert s.command_touches_secret("cat ~/.aws/credentials")

    def test_pipe_to_secret_read(self):
        # N4: a pipe must not hide a secret-file read.
        assert s.command_touches_secret("grep pw .env|cat")

    def test_extra_secret_file_types(self):
        # N3: keystores, npm/pypi rc, kube config, generic .token.
        for p in (
            "/certs/store.p12",
            "/certs/store.pfx",
            "/app/keystore.jks",
            "/home/u/.npmrc",
            "/home/u/.pypirc",
            "/home/u/.kube/config",
            "/run/session.token",
        ):
            assert s.is_secret_path(p), p

    def test_url_embedded_credential_redacted(self):
        # N2: scheme://user:PASSWORD@host
        out = s.scrub("DATABASE_URL=postgres://user:s3cr3tpw@db.host/app")
        assert "s3cr3tpw" not in out and R in out

    def test_host_port_url_not_redacted(self):
        # No userinfo '@' → not a credential URL, leave intact.
        assert s.scrub("http://example.com:8080/path") == "http://example.com:8080/path"

    def test_aws_secret_access_key_label(self):
        out = s.scrub("aws_secret_access_key = wJalrXUtnFEMIK7MDENGbPxRfiCYKEY")
        assert "wJalrXUtnFEMIK7MDENGbPxRfiCYKEY" not in out and R in out

    def test_value_equal_to_label_not_mangled(self):
        # N1: span redaction, not first-occurrence substring replace.
        assert s.scrub("password: password") == "password: [REDACTED]"

    def test_quoted_password_with_spaces_fully_redacted(self):
        # Codex P1: a quoted password/passphrase containing whitespace must be
        # redacted WHOLE, not just up to the first space.
        out = s.scrub('password: "hunter 2 correct horse"')
        assert "hunter" not in out and "horse" not in out and R in out
        # value words chosen NOT to be substrings of the label ("passphrase").
        out2 = s.scrub("passphrase = 'zebra quux mango token'")
        assert "zebra" not in out2 and "mango" not in out2 and R in out2

    def test_env_quoted_multiword_secret_fully_redacted(self):
        # Codex P1 (round 2): the env-assignment path must ALSO redact a quoted
        # multi-word value whole — for secret-hinted keys the password-label
        # pattern does NOT catch, the env pattern is the only line of defence,
        # and its value group used to stop at the first space (tail leaked).
        for line in (
            "MY_SECRET='correct horse battery'",
            "AWS_SECRET_ACCESS_KEY='correct horse battery'",
            "DB_PASSWORD='correct horse battery'",  # no \b between '_' and 'P'
            'API_TOKEN="alpha bravo charlie"',
        ):
            out = s.scrub(line)
            assert R in out, line
            assert "horse" not in out and "battery" not in out and "charlie" not in out, line

    def test_underscore_prefixed_password_label_caught(self):
        # (?<![A-Za-z]) anchor: DB_PASSWORD: <value> free-text form is redacted
        # even though \b would not match inside the underscore-joined label.
        out = s.scrub("DB_PASSWORD: hunter2secretvalue")
        assert R in out and "hunter2secretvalue" not in out

    def test_env_quoted_value_without_secret_hint_preserved(self):
        # The secret-key-name gate still applies: a quoted value under a benign
        # key (no KEY/SECRET/TOKEN/… in the name) must NOT be redacted.
        assert s.scrub("MESSAGE='hello world foo'") == "MESSAGE='hello world foo'"


# ── scrub: bare-value credential shapes (the captured-output case) ────────


class TestScrubRedactsBareProviderTokens:
    """Credential shapes that arrive with NO label.

    Captured terminal output is the motivating case: a token printed by a CLI
    lands in the capture as a naked value, so only its SHAPE can save it. The
    labeled/assignment patterns never see it. Values here are synthetic.
    """

    def test_anthropic_setup_token(self):
        # ``sk-`` keys carry interior hyphens; an [A-Za-z0-9]-only class stops
        # at the first one, far short of any length floor, and passes it through.
        assert R in s.scrub("sk-ant-oat01-" + "A" * 40)

    def test_openrouter_key(self):
        assert R in s.scrub("sk-or-v1-" + "b" * 48)

    def test_openai_project_key(self):
        assert R in s.scrub("sk-proj-" + "c" * 40)

    def test_groq_key(self):
        assert R in s.scrub("gsk_" + "d" * 40)

    def test_nvidia_nim_key(self):
        assert R in s.scrub("nvapi-" + "e" * 40)

    def test_tavily_key(self):
        assert R in s.scrub("tvly-" + "f" * 32)

    def test_github_fine_grained_pat(self):
        assert R in s.scrub("github_pat_" + "g" * 40)

    def test_jwt(self):
        assert R in s.scrub("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhIn0." + "h" * 40)

    def test_jwt_with_empty_claims_payload(self):
        # `{}` encodes to `e30` — a valid signed JWT whose second segment does
        # not begin `eyJ`. Requiring that prefix on the payload missed the
        # whole bearer token.
        assert R in s.scrub("Bearer eyJhbGciOiJIUzI1NiJ9.e30." + "h" * 43)

    def test_jwt_with_whitespace_prefixed_payload(self):
        # A JSON payload with leading whitespace base64-encodes to a segment
        # starting `IH`/`ICJ` — still a valid JWT the payload-prefix assumption
        # let through.
        assert R in s.scrub("eyJhbGciOiJIUzI1NiJ9.IHsiYSI6MX0." + "h" * 43)

    def test_bare_token_alone_on_its_own_line(self):
        # The captured-output shape: no label, no assignment, just the value
        # surrounded by prose the tool printed around it.
        out = s.scrub("Your token (valid for 1 year):\n\nsk-ant-oat01-" + "Z" * 40 + "\n")
        assert R in out
        assert "Z" * 40 not in out


class TestScrubRedactsStructuredCredentials:
    """Credentials identified by STRUCTURE rather than a vendor prefix."""

    def test_discord_webhook_url(self):
        out = s.scrub("https://discord.com/api/webhooks/123456789012345678/" + "A" * 60)
        assert R in out
        assert "A" * 60 not in out

    def test_discord_webhook_url_alt_host(self):
        out = s.scrub("https://discordapp.com/api/webhooks/987654321098765432/" + "B" * 60)
        assert R in out

    def test_telegram_bot_token_bare(self):
        out = s.scrub("1234567890:AA" + "C" * 33)
        assert R in out
        assert "C" * 33 not in out

    def test_telegram_bot_token_in_api_url(self):
        # The form Genesis itself constructs (guardian alert, backup.sh,
        # install.sh) and therefore the form most likely to reach a pane tail.
        # A left anchor that rejects any preceding word character kills this,
        # because the id is preceded by the literal "bot".
        url = "https://api.telegram.org/bot7891234567:AAG1a2b3c4d5" + "e" * 24 + "/sendMessage"
        out = s.scrub(url)
        assert R in out, "token unredacted in the vendor's own URL form"
        assert "AAG1a2b3c4d5" not in out

    def test_telegram_bot_token_at_vendor_documented_length(self):
        # Telegram's public Bot API example carries a 34-char secret half. A
        # floor derived from one locally-observed token has no margin and
        # silently passes anything shorter.
        doc_shape = "110201543:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"
        assert len(doc_shape.split(":")[1]) == 34
        assert R in s.scrub(doc_shape)


class TestScrubKeepsHyphenatedLookalikes:
    """The widened classes must not eat ordinary hyphenated text."""

    def test_short_sk_fragment(self):
        assert R not in s.scrub("sk-1")

    def test_hyphenated_prose(self):
        text = "a well-documented self-healing check-and-repair reconciliation pass"
        assert R not in s.scrub(text)

    def test_branch_name(self):
        assert R not in s.scrub("fix/scrub-capture-hygiene-and-more-words-here")

    def test_timestamps_and_ports_are_not_telegram_tokens(self):
        # Discriminating negatives for the digits:secret shape — these carry the
        # colon-separated form and must still survive.
        for benign in (
            "elapsed 18:13",
            "2026-09-01T12:34:56Z",
            "port 8080:8080 mapped",
            "sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
        ):
            assert R not in s.scrub(benign), benign

    def test_uuid_is_not_a_provider_token(self):
        assert R not in s.scrub("bed2f4dd-4224-4fe3-94b2-e18c9f99e0e3")

    def test_git_sha_is_not_a_token(self):
        assert R not in s.scrub("0400c706186786ccc92e8a8d7904773e7ed5f8b1")

    def test_timestamp_pair_is_not_a_telegram_token(self):
        assert R not in s.scrub("elapsed 18:13")

    def test_plain_discord_url_without_token(self):
        assert R not in s.scrub("https://discord.com/channels/123/456")


# ── scrub: bounded work on hostile input ─────────────────────────────────


class TestScrubDoesNotBacktrackCatastrophically:
    """``scrub`` runs inside a PostToolUse hook and on captured terminal tails,
    so its input is arbitrary machine output — long unbroken alphanumeric runs
    (base64 blobs, minified bundles, hex dumps) are ordinary, not adversarial.

    Greedy unbounded quantifiers followed by a required literal backtrack
    quadratically on exactly that shape. The threshold is deliberately loose:
    the unfixed patterns take ~30s on this input, so a multi-second ceiling
    separates linear from quadratic without being sensitive to machine speed.
    """

    def test_long_alphanumeric_run_completes_promptly(self):
        import time

        blob = "eyJ" + "A" * 40000
        start = time.perf_counter()
        s.scrub(blob)
        elapsed = time.perf_counter() - start
        assert elapsed < 5.0, f"scrub took {elapsed:.1f}s — quadratic backtracking"

    def test_long_value_still_redacted_after_bounding(self):
        # Guard the fix did not over-correct into a fail-open: bounding the KEY
        # must not stop a long VALUE from being redacted.
        assert R in s.scrub("API_SECRET=" + "y" * 9000)

    def test_long_url_password_still_redacted_after_bounding(self):
        assert R in s.scrub("https://user:" + "p" * 900 + "@host.example/path")


class TestBoundingNeverFailsOpen:
    """Bounding a repeat to stop quadratic backtracking must not stop a real
    secret being redacted — the failure mode is silent, so each bound needs a
    control on the side it does NOT protect.

    The first attempt bounded the env-assignment KEY at 64. That did not merely
    miss long keys: it slid the match FORWARD past the name's secret-ish prefix,
    so `_SECRET_KEY_HINT` no longer saw `SECRET_`/`TOKEN_` and redaction stopped
    entirely. And it bounded a URL span labelled "hostname" that is in fact the
    USERINFO, capping usernames for no perf benefit at all.
    """

    # A value with no vendor prefix and no label: only the arm under test can
    # match it, so a pass cannot be borrowed from another pattern.
    UNLABELLED = "9f8e7d6c5b4a39281706abcdef0123456789"

    def test_the_isolation_control_holds(self):
        assert R not in s.scrub(self.UNLABELLED), (
            "the bare value is caught by some other arm — the tests below would "
            "pass without proving anything about the arm under test"
        )

    def test_long_env_key_is_still_redacted(self):
        for n in (10, 64, 65, 120, 400):
            line = f"SECRET_{'A' * n}={self.UNLABELLED}"
            assert R in s.scrub(line), f"env key of {n + 7} chars silently unredacted"

    def test_long_url_userinfo_is_still_redacted(self):
        for n in (5, 253, 254, 600):
            url = f"https://{'u' * n}:{'p' * 40}@host.example/path"
            assert R in s.scrub(url), f"userinfo of {n} chars silently unredacted"

    def test_long_url_scheme_is_still_redacted(self):
        # The SECOND bound tried on this pattern, and the same failure as the
        # first: RFC 3986 puts no ceiling on a scheme, so a 32-char cap simply
        # stopped redacting past it. Both bounds are gone — the pattern no
        # longer matches the scheme at all — so no length may reintroduce this.
        for n in (3, 32, 33, 40, 300):
            scheme = "a" + "1" * n
            url = f"{scheme}://user:{self.UNLABELLED}@host.example/path"
            assert R in s.scrub(url), f"scheme of {n + 1} chars silently unredacted"

    def test_url_password_with_empty_username_is_redacted(self):
        # `redis://:pw@host` is the form a generated DSN emits. Nothing else in
        # this module recognises an unlabelled password, so requiring at least
        # one username character wrote it to the log in plaintext.
        for url in (
            f"https://:{self.UNLABELLED}@host.example/path",
            f"redis://:{self.UNLABELLED}@192.0.2.10:6379/0",
        ):
            assert R in s.scrub(url), f"empty-username password unredacted: {url}"

    def test_dropping_the_scheme_did_not_widen_the_match(self):
        # The control on the other side: `://` is no longer preceded by a
        # scheme in the pattern, so these must still be left alone.
        for text in (
            "http://example.com/a:b@c",  # colon and @ in the PATH
            "https://host.example:8080/path",  # host:port, no @
            "see foo:bar@baz for details",  # no `://` at all
            "https://github.com/WingedGuardian/GENesis-AGI",
        ):
            assert R not in s.scrub(text), f"over-redacted: {text}"

    def test_long_secret_value_is_still_redacted(self):
        # The side the original bounding DID protect — kept as a guard so a
        # future fix cannot trade one direction for the other.
        assert R in s.scrub("API_SECRET=" + "y" * 9000)


class TestStructuredCredentialsAreCaseInsensitive:
    """Hosts and schemes are case-insensitive per RFC 3986, and real logs carry
    both forms."""

    def test_discord_webhook_uppercase_host(self):
        assert R in s.scrub("https://DISCORD.COM/api/webhooks/123456789012345678/" + "A" * 60)

    def test_discord_webhook_uppercase_scheme(self):
        assert R in s.scrub("HTTPS://discord.com/api/webhooks/123456789012345678/" + "A" * 60)

    def test_discord_webhook_mixed_case_app_host(self):
        assert R in s.scrub("https://DiscordApp.com/api/webhooks/123456789012345678/" + "A" * 60)

    def test_lowercase_still_works(self):
        assert R in s.scrub("https://discord.com/api/webhooks/123456789012345678/" + "A" * 60)


class TestEnvAssignmentAnchorKeepsBaselineRecall:
    """The anchor that removes the quadratic behaviour must not cost recall the
    shipping version already had."""

    V = "9f8e7d6c5b4a39281706abcdef0123456789"

    def test_underscore_prefixed_secret_name_still_redacted(self):
        assert R in s.scrub(f"_MY_SECRET={self.V}")

    def test_plain_secret_name_still_redacted(self):
        assert R in s.scrub(f"SECRET_KEY={self.V}")

    def test_empty_quoted_value_is_not_a_secret(self):
        # The dominant historical false positive: an ordinary code constant
        # whose NAME contains a secret word and whose value is empty.
        # MEASURED (PR #1580 body): all 16 assignments the value floor stopped
        # matching over 779,899 tracked lines were EMPTY — so the floor's whole
        # measured precision gain lives at length zero, and the exclusion stops
        # there.
        assert R not in s.scrub('_OAUTH_SRC=""')

    def test_short_quoted_value_is_still_redacted(self):
        # A quoted value under a secret-hint name is redacted at ANY non-zero
        # length: the parent redacted `API_KEY="abc"` and a length floor above
        # 1 quietly traded that recall for a precision gain the corpus
        # measurement attributes entirely to empty values. Real short secrets
        # exist (a 4-digit PIN, a test token); over-redacting a short config
        # word is this module's cheap direction.
        assert R in s.scrub('API_KEY="abc"')
        assert R in s.scrub("AUTH_TOKEN='12'")

    def test_short_quoted_value_with_spaces_is_redacted(self):
        assert R in s.scrub("API_KEY='a b'")

    def test_short_unquoted_value_is_left_alone(self):
        # The unquoted floor stays at 6: with no closing delimiter a short
        # unquoted word (`API_MODE=on`) is far likelier config than credential.
        assert R not in s.scrub("API_MODE=on")


class TestScrubIsLinearAcrossInputShapes:
    """A perf claim measured on one input shape is not a perf claim.

    The first regression here passed its benchmark because the benchmark was
    drawn from the exact character class the anchor excluded — the test
    validated the fix's own assumption. This matrix spans the classes that
    drive the env-assignment arm differently, so a pattern edit cannot go
    quadratic on one shape while the suite stays green on another.

    The 5s ceiling is deliberately loose (machine-speed tolerant): the broken
    shapes measured 13-16 SECONDS, healthy ones under 100ms.
    """

    SHAPES = {
        "all_alnum": "eyJ" + "A" * 40000,
        "underscore_pairs": "A_" * 20000,
        "screaming_snake": "_".join("ABCDEFGH" for _ in range(5000)),
        "sparse_underscores": ("A" * 199 + "_") * 200,
        "quoted_wall": '"' + "x" * 40000,
        "url_wall": "https://u:" + "p" * 40000,
        # PEM armour is the one arm that must reason ACROSS lines, so it is the
        # one that can go quadratic on repeated markers. Both directions of the
        # half-visible case belong in the matrix too: each drives the adjacent
        # key-material walk rather than the matched-pair path.
        "repeated_pem_headers": "-----BEGIN RSA PRIVATE KEY-----\n" * 8192,
        "repeated_pem_footers": "-----END RSA PRIVATE KEY-----\n" * 8192,
        "pem_header_then_body": (
            "-----BEGIN RSA PRIVATE KEY-----\n" + ("QUFB" * 16 + "\n") * 4000
        ),
        # Decoration recognition inspects the TAIL of every line, so the two
        # shapes that exercise it belong here: a wall of decorated body lines,
        # and prose whose lines end in a long token (the near-miss that must
        # stay cheap as well as stay OUT of the key-material class).
        "decorated_body_wall": ("2026-09-02 12:00:00 " + "QUFB" * 16 + "\n") * 4000,
        # Many FAILED candidates, not one successful token: an unbounded
        # segment repeat rescans the remaining suffix from every start, which
        # is quadratic on exactly the input that never matches. MEASURED
        # before bounding: 48/96/192KB = 350/1587/5319ms, so a full 256KB
        # capture crossed the scrub timeout and the whole diagnostic was
        # discarded.
        "failed_jwt_candidates": ("-eyJ" + "A" * 8) * 21845,
        "long_tail_prose": (
            "crash at 0400c706186786ccc92e8a8d7904773e7ed5f8b1abc\n" * 6000
        ),
    }

    @pytest.mark.parametrize("shape", sorted(SHAPES))
    def test_shape_completes_promptly(self, shape):
        import time

        start = time.perf_counter()
        s.scrub(self.SHAPES[shape])
        elapsed = time.perf_counter() - start
        assert elapsed < 5.0, f"{shape}: {elapsed:.1f}s — quadratic behaviour"


class TestEnvKeyCeilingResidual:
    """The {2,512}+ ceiling has ONE residual, accepted deliberately and pinned
    here so it is a stated behaviour, not a surprise.

    The lookbehind admits a match start after `_` (that is what keeps
    `2FA_TOKEN=` catchable), so a key LONGER than 512 chars with interior
    underscores can match a late suffix that no longer contains the secret-ish
    hint — and the value is then not redacted by THIS arm. Exposure is zero
    measured (the longest real key on this install is 31 chars); this test
    firing in anger is the trigger to revisit the ceiling.
    """

    V = "9f8e7d6c5b4a39281706abcdef0123456789"

    def test_keys_up_to_the_ceiling_redact(self):
        for n in (31, 120, 400, 505):
            assert R in s.scrub(f"SECRET_{'A' * n}={self.V}"), f"key len {n + 7}"

    def test_the_documented_residual_at_600_chars(self):
        # No interior underscore after SECRET_ -> lookbehind blocks every
        # restart, so an over-ceiling key is a CLEAN MISS (better than the old
        # fail-open, which broke redaction at 65 chars).
        out = s.scrub(f"SECRET{'A' * 600}={self.V}")
        assert R not in out  # documented: clean miss past the ceiling


class TestDiffLineTokensAreRedacted:
    """A token on a git-diff removed line arrives as `-<token>` with no
    separator. The version on main redacts these; an anchor that excludes `-`
    from the start position regressed them to raw. Pane tails routinely hold
    `git diff` / `git log -p` output, so this is an ordinary shape."""

    @pytest.mark.parametrize(
        "line",
        [
            "-ghp_" + "a" * 36,
            "-AKIAIOSFODNN7EXAMPLE",
            "-AIza" + "c" * 35,
            "-sk-ant-oat01-" + "T" * 40,
            "+ghp_" + "a" * 36,  # added lines too
        ],
    )
    def test_diff_prefixed_token_redacts(self, line):
        assert R in s.scrub(line), line[:30]

    def test_hyphenated_prose_still_survives(self):
        # The negatives that justified the old exclusion must keep passing.
        assert R not in s.scrub(
            "a well-documented self-healing check-and-repair reconciliation pass"
        )


class TestPemPrivateKeysAreRedacted:
    """`cat ~/.ssh/id_ed25519` in the last 200 lines of a pane is an ordinary
    accident and the highest-value secret on the box. No shape pattern can
    catch a base64 body; the BEGIN/END armour can."""

    def _pem(self, kind="OPENSSH"):
        body = "\n".join("QUFB" * 16 for _ in range(6))
        # kind="" is the real PKCS#8 form `BEGIN PRIVATE KEY` — single space,
        # not the double space naive interpolation produces.
        label = f"{kind} PRIVATE KEY" if kind else "PRIVATE KEY"
        return f"-----BEGIN {label}-----\n{body}\n-----END {label}-----"

    @pytest.mark.parametrize("kind", ["OPENSSH", "RSA", "EC", ""])
    def test_pem_block_is_redacted(self, kind):
        text = f"here is the file:\n{self._pem(kind)}\nafter"
        out = s.scrub(text)
        assert "QUFB" not in out, f"{kind or 'generic'} PEM body survived"
        assert "here is the file" in out and "after" in out

    def test_unterminated_header_redacts_the_key_run(self):
        """A HALF-VISIBLE key must still be redacted.

        This assertion used to read `"QUFB" in out` — it pinned a live leak.
        The capture window (`-S -200`) and the 256KB input cap both cut at
        arbitrary positions, so a key whose END marker was clipped away reached
        the log with its body intact. Requiring BOTH delimiters means the
        clipped case is exactly the case that leaks.
        """
        import time

        blob = "-----BEGIN OPENSSH PRIVATE KEY-----\n" + "\n".join(
            "QUFB" * 16 for _ in range(400)
        )
        start = time.perf_counter()
        out = s.scrub(blob)
        assert time.perf_counter() - start < 5.0
        assert "QUFB" not in out, "clipped-END key body survived"

    def test_orphan_end_marker_redacts_everything_above_it(self):
        """The mirror case: the BEGIN scrolled off the top of the window.

        Everything above a delimiter nothing opened is the key's, so it all
        goes. That DOES discard any diagnostic printed before the key — the
        deliberate price of never inspecting the body to guess where the key
        starts, which is the question that produced a fresh defect every review
        round.
        """
        body = "\n".join("QUFB" * 16 for _ in range(6))
        text = f"earlier diagnostic\n{body}\n-----END RSA PRIVATE KEY-----\nafter"
        out = s.scrub(text)
        assert "QUFB" not in out, "clipped-BEGIN key body survived"
        assert "after" in out, "output below the key was discarded too"

    def test_a_marker_that_does_not_end_its_line_is_a_mention(self):
        """A delimiter that ENDS its line is armour; one that does not is a
        mention, and a mention costs nothing.

        This is the whole distinction the scanner rests on, so both directions
        are pinned. A grep hit closes a quote, source closes a string, prose
        runs on — none of them end with the delimiter, so the surrounding
        diagnostic survives intact.
        """
        text = (
            "line one of the crash\n"
            "tests/a.py:12:  key = '-----BEGIN RSA PRIVATE KEY-----'\n"
            "see -----BEGIN RSA PRIVATE KEY----- for the format\n"
            "line four of the crash\n"
        )
        out = s.scrub(text)
        for keep in ("line one of the crash", "see -----BEGIN", "line four"):
            assert keep in out, f"{keep!r} was blanked by a mention:\n{out}"

    def test_an_unpaired_armour_line_redacts_to_that_end_of_the_capture(self):
        """The stated cost of the design, pinned so it stays a decision.

        A delimiter ENDING its line with no partner is treated as a key whose
        other delimiter the window cut off, and redaction runs to that end of
        the input. A bare delimiter echoed into a log therefore takes the rest
        of the capture with it. Accepted: in a crash tail a line that ends in
        exactly this text is overwhelmingly a real key, and the alternative —
        inspecting the body to decide — is the generator this design removes.
        """
        text = "before the key\n-----BEGIN RSA PRIVATE KEY-----\nafter the key\n"
        out = s.scrub(text)
        assert "before the key" in out, "output ABOVE an unpaired BEGIN is not the key's"
        assert "after the key" not in out, (
            "an unpaired BEGIN must be treated as a key running to the bottom"
        )

    def test_repeated_unmatched_headers_stay_linear(self):
        """The measured quadratic: the old both-delimiter regex retried its
        cross-line body scan at EVERY header, 25.5s on a 256KB input of
        repeated headers (ratio 4.0 at 2x input) — past the exit-capture
        timeout, so the whole diagnostic was discarded."""
        import time

        hdr = "-----BEGIN RSA PRIVATE KEY-----\n"
        blob = hdr * (262144 // len(hdr))
        start = time.perf_counter()
        s.scrub(blob)
        assert time.perf_counter() - start < 5.0

    def test_mismatched_armour_labels_still_redact(self):
        body = "\n".join("QUFB" * 16 for _ in range(4))
        text = f"-----BEGIN OPENSSH PRIVATE KEY-----\n{body}\n-----END RSA PRIVATE KEY-----"
        assert "QUFB" not in s.scrub(text)

    def test_crlf_line_endings_are_handled(self):
        body = "\r\n".join("QUFB" * 16 for _ in range(4))
        text = f"-----BEGIN RSA PRIVATE KEY-----\r\n{body}\r\n-----END RSA PRIVATE KEY-----"
        assert "QUFB" not in s.scrub(text)

    def test_legacy_encrypted_armour_puts_headers_before_the_body(self):
        """RFC 1421 / OpenSSL legacy-encrypted armour — what
        `openssl genrsa -aes128 -traditional` and `ssh-keygen -m PEM -N` emit —
        carries `Proc-Type:`/`DEK-Info:` and a BLANK LINE between the marker and
        the base64.

        VERIFIED against a real openssl artifact when the scanner still looked
        at the body: 14 of 14 visible body lines reached the log, because the
        walk expected material on the very next line. Nothing inspects the body
        now, so the shape cannot matter — this stays as the regression pin.
        """
        body = "\n".join("QUFB" * 16 for _ in range(6))
        text = (
            "-----BEGIN RSA PRIVATE KEY-----\n"
            "Proc-Type: 4,ENCRYPTED\n"
            "DEK-Info: AES-128-CBC,B6F35A9DA8465EEE6BD4B061D097D3C5\n"
            "\n"
            f"{body}\n"
        )  # END deliberately absent: the capture window cut it off
        assert "QUFB" not in s.scrub(text), "encrypted-armour body survived"

    def test_encrypted_pkcs8_armour_is_redacted(self):
        body = "\n".join("QUFB" * 16 for _ in range(4))
        text = f"-----BEGIN ENCRYPTED PRIVATE KEY-----\n{body}\n-----END ENCRYPTED PRIVATE KEY-----"
        assert "QUFB" not in s.scrub(text)

    def test_pgp_secret_key_block_is_redacted(self):
        """`gpg --export-secret-keys -a` armour says PRIVATE KEY BLOCK."""
        body = "\n".join("lQVYBGhA" * 8 for _ in range(4))
        text = f"-----BEGIN PGP PRIVATE KEY BLOCK-----\n{body}\n-----END PGP PRIVATE KEY BLOCK-----"
        assert "lQVYBGhA" not in s.scrub(text)

    def test_the_short_final_body_line_is_redacted_too(self):
        """A base64 body's LAST line is short by construction (a 2048-bit RSA
        key ends in a 24-character line), and under decoration it satisfied
        neither a long-run floor nor a whole-line base64 test — so it survived
        while the rest of the key was covered. Nothing measures the body now.
        """
        body = "\n".join("QUFB" * 16 for _ in range(3))
        text = f"-----BEGIN RSA PRIVATE KEY-----\n{body}\nQUFBQUFB\n"
        out = s.scrub(text)
        assert "QUFBQUFB" not in out, f"key tail survived:\n{out}"

    def test_two_unrelated_markers_do_not_swallow_the_span(self):
        """The classic shape: one `grep` hit names a BEGIN, another names an
        END, and everything between them is ordinary diagnostic output. Pairing
        them destroys the crash context the log exists for.

        VERIFIED before the interior check existed: 7 diagnostic lines in, 1
        out.
        """
        text = "\n".join(
            ["tests/a.py:12:  key = '-----BEGIN RSA PRIVATE KEY-----'"]
            + [f"crash line {i} KEEPME" for i in range(1, 7)]
            + ["tests/b.py:99:  end = '-----END RSA PRIVATE KEY-----'"]
            + ["crash line 7 KEEPME"]
        )
        out = s.scrub(text)
        kept = sum(1 for ln in out.splitlines() if "KEEPME" in ln)
        assert kept == 7, f"only {kept}/7 diagnostic lines survived:\n{out}"

    def test_a_real_block_is_still_redacted_whole(self):
        """Guard for the check above: the interior test must not stop a genuine
        block — whose interior IS key material — from being redacted."""
        body = "\n".join("QUFB" * 16 for _ in range(20))
        text = f"before\n-----BEGIN RSA PRIVATE KEY-----\n{body}\n-----END RSA PRIVATE KEY-----\nafter"
        out = s.scrub(text)
        assert "QUFB" not in out
        assert "before" in out and "after" in out

    # ── captured output is frequently DECORATED ────────────────────────────
    # A column-0 test for "is this line key material" is an assumption about
    # the CAPTURE, not about the key. Enumerated as a class rather than as the
    # one shape a reviewer happened to name: MEASURED across 7 decorations x 3
    # clipping states, 4 decorations wrote the whole body out before this was
    # handled, while plain / indented / diff-`+` did not — and those three pass
    # only because `+` is a base64 character and `.strip()` covers indentation.
    # Passing by accident of the alphabet is not coverage.
    _DECORATIONS = {
        "log_timestamp": lambda ln: f"2026-09-02 12:00:00 {ln}",
        "journalctl": lambda ln: f"host genesis[123]: {ln}",
        "diff_removed": lambda ln: f"-{ln}",
        "diff_added": lambda ln: f"+{ln}",
        "indented": lambda ln: f"    {ln}",
        "pipe_gutter": lambda ln: f"  | {ln}",
    }

    def _armoured(self, kind="RSA"):
        """Real RFC 1421 shape: metadata headers, a blank line, then body."""
        body = [("QUFB" * 16) for _ in range(6)]
        return (
            [f"-----BEGIN {kind} PRIVATE KEY-----",
             "Proc-Type: 4,ENCRYPTED",
             "DEK-Info: AES-128-CBC,B6F35A9DA8465EEE6BD4B061D097D3C5",
             ""]
            + body
            + [f"-----END {kind} PRIVATE KEY-----"]
        )

    @pytest.mark.parametrize("decoration", sorted(_DECORATIONS))
    @pytest.mark.parametrize("clip", ["paired", "end_clipped", "begin_clipped"])
    def test_decorated_key_material_is_redacted(self, decoration, clip):
        lines = self._armoured()
        if clip == "end_clipped":
            lines = lines[:-1]
        elif clip == "begin_clipped":
            lines = lines[1:]
        decorate = self._DECORATIONS[decoration]
        out = s.scrub("\n".join(decorate(ln) for ln in lines))
        assert "QUFB" not in out, f"{decoration}/{clip} body survived:\n{out}"

    def test_a_decorated_mention_is_still_only_a_mention(self):
        """Decoration must not turn a mention into armour: the test is what
        ENDS the line, and a decorated grep hit still closes its quote."""
        text = "\n".join(
            [f"2026-09-02 12:00:0{i} crash line {i} KEEPME" for i in range(1, 4)]
            + ["2026-09-02 12:00:04 a.py:1: k = '-----BEGIN RSA PRIVATE KEY-----'"]
            + [f"2026-09-02 12:00:0{i} crash line {i} KEEPME" for i in range(5, 8)]
        )
        out = s.scrub(text)
        kept = sum(1 for ln in out.splitlines() if "KEEPME" in ln)
        assert kept == 6, f"only {kept}/6 decorated diagnostic lines survived:\n{out}"

    def test_a_serialized_block_on_one_line_is_redacted(self):
        """A PEM block serialized onto ONE line — a JSON log field, an escaped
        env value — carries BOTH markers in that line, and neither ends it.

        Both-markers-in-one-line is a closed test no mention can satisfy by
        accident in the shapes the mention pins cover (a grep hit names one
        marker per line), so redacting the whole line is safe and line-granular
        — the documented safe direction for a one-line block.
        """
        text = (
            "before\n"
            '{"key":"-----BEGIN PRIVATE KEY-----\\nMIIEvQIBADANBg\\n'
            '-----END PRIVATE KEY-----"}\n'
            "after"
        )
        out = s.scrub(text)
        assert "MIIEvQIBADANBg" not in out, f"one-line key body survived:\n{out}"
        assert "before" in out and "after" in out

    def test_a_one_line_mention_of_both_markers_is_the_accepted_cost(self):
        """Pinned as a DECISION: a single line naming both markers (a grep -e
        pair, a doc sentence) is redacted. One diagnostic line lost is the
        cheap direction; a serialized real key persisted is not."""
        out = s.scrub(
            "grep -e '-----BEGIN RSA PRIVATE KEY-----'"
            " -e '-----END RSA PRIVATE KEY-----' dump.log"
        )
        assert out == R

    def test_a_certificate_is_not_a_private_key(self):
        """Only PRIVATE KEY armour redacts. A certificate is public material,
        and treating it as a key would blank ordinary TLS diagnostics."""
        body = "\n".join("Q0VSVA" * 8 for _ in range(4))
        text = f"-----BEGIN CERTIFICATE-----\n{body}\n-----END CERTIFICATE-----"
        out = s.scrub(text)
        assert "Q0VSVA" in out, "a public certificate was redacted as a key"


class TestAdditionalVendorPrefixes:
    @pytest.mark.parametrize(
        "tok",
        [
            "sk_live_" + "a" * 24,          # Stripe secret
            "rk_live_" + "b" * 24,          # Stripe restricted
            "ASIA" + "QRSTUVWXYZ12345A",    # AWS STS temporary
            "npm_" + "c" * 36,
            "pypi-" + "d" * 60,
            "csk-" + "e" * 48,  # Cerebras — a miss the left-anchor exposed
        ],
    )
    def test_prefix_redacts(self, tok):
        assert R in s.scrub("value: " + tok), tok[:16]

    def test_asia_the_word_is_not_a_credential(self):
        assert R not in s.scrub("shipping to ASIA next week")

    def test_stripe_lookalike_prose_survives(self):
        assert R not in s.scrub("the sk_live_migration plan doc")


class TestPatternsStayPortable:
    """The scrubber runs under whatever bare `python3` the install has —
    `scripts/cc_exit_capture.sh` invokes it by name, deliberately NOT the venv
    interpreter, so a broken venv cannot break the dying-pane capture.

    Possessive quantifiers (`*+`, `{m,n}+`) are Python 3.11+ ONLY (bpo-433030).
    An install whose system `python3` is older — Ubuntu 22.04 ships 3.10, and
    `scripts/install.sh` installs `python3.12` as a SEPARATE binary rather than
    replacing it — would raise `re.error` at import, and every captured tail
    would be withheld forever. Plain bounded repeats give the same linearity
    (MEASURED: whole-blob scrubbing stays linear, 39KB/78KB/156KB =
    349/705/1441ms) and the same matches (MEASURED: 0 differing outputs over
    20,270 strings).
    """

    def test_no_possessive_quantifiers_in_any_compiled_pattern(self):
        """Checks the COMPILED patterns, not the file text — prose may name the
        construct (this module's own comments do); only a pattern can break the
        import."""
        import re as _re

        # `\+\+` covers the possessive one-or-more (`x++`), which the original
        # detector missed: `[A-Z0-9_]++` would have passed this guard and then
        # raised `re.error` at import on Python < 3.11, withholding every tail.
        possessive = _re.compile(r"(?:\*\+|\?\+|\+\+|\{\d+(?:,\d*)?\}\+)")
        offenders = {
            name: possessive.findall(obj.pattern)
            for name, obj in vars(s).items()
            if isinstance(obj, _re.Pattern) and possessive.search(obj.pattern)
        }
        assert not offenders, (
            f"possessive quantifier(s) in {offenders} require Python 3.11+; "
            "the hook must import under the install's bare python3"
        )

    def test_the_portability_guard_can_actually_fail(self):
        """Guard-the-guard: the check above reads `.pattern` off module-level
        compiled regexes, so it is worth proving it SEES one."""
        import re as _re

        possessive = _re.compile(r"(?:\*\+|\?\+|\+\+|\{\d+(?:,\d*)?\}\+)")
        assert possessive.search(r"(?P<key>_*+[A-Z]{2,512}+)")
        assert possessive.search(r"(?P<key>[A-Z0-9_]++)")  # possessive one-or-more
        assert not possessive.search(r"(?P<key>_{0,4}[A-Z]{2,512})")


class TestHttpCredentialHeaders:
    """HTTP credential headers: the whole header value is the secret.

    A header value is a scheme plus a token, a parameter list (Digest, AWS
    SigV4) or cookie pairs, so any rule that parses it misses some shape. The
    whole value is withheld instead, up to its closing quote or the end of the
    line, wherever the label appears: a raw header, a curl argument, a dict or
    JSON key, or an escaped key inside a serialized string.
    """

    TOKEN = "Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5MA"  # pragma: allowlist secret

    @pytest.mark.parametrize(
        "text, secret",
        [
            (f"Authorization: Bearer {TOKEN}", TOKEN),
            (f"authorization: bearer {TOKEN}", TOKEN),
            (f"Proxy-Authorization: Bearer {TOKEN}", TOKEN),
            (f"Authorization: {TOKEN}", TOKEN),
            ("Authorization: Basic YTpi", "YTpi"),
            ("Authorization: Basic YWI6Y2Q=", "YWI6Y2Q="),
            ("Authorization: MyVeryLongScheme abcdefghijklmnop", "abcdefghijklmnop"),
            (
                'Authorization: Digest username="alice", response="0123456789abcdef0123456789abcdef"',
                "0123456789abcdef0123456789abcdef",
            ),
            (
                "Authorization: AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20261018/us-east-1/s3/aws4_request, "
                "SignedHeaders=host, Signature=fe5f80f77d5fa3beca038a248ff027d0445342fe2855ddc963176630326f1024",
                "fe5f80f77d5fa3beca038a248ff027d0445342fe2855ddc963176630326f1024",
            ),
            ("Cookie: SID=31d4d96e407aad42", "31d4d96e407aad42"),
            ("Cookie: session=abcdefghijklmnop", "abcdefghijklmnop"),
            ("Set-Cookie: SID=31d4d96e407aad42; Path=/; HttpOnly", "31d4d96e407aad42"),
            (f'curl -H "Authorization: Bearer {TOKEN}" https://api.example.com/v1', TOKEN),
            ("headers={'authorization': 'Basic dXNlcjpwYXNz'}", "dXNlcjpwYXNz"),
            ('{"authorization": "Basic dXNlcjpwYXNz"}', "dXNlcjpwYXNz"),
            ('"{\\"cookie\\": \\"SID=31d4d96e407aad42\\"}"', "31d4d96e407aad42"),
            (f"Bearer {TOKEN}", TOKEN),
            ("Bearer station-token", "station-token"),
            ("Bearer secret", "secret"),
            ("Bearer abcdefghijklmno", "abcdefghijklmno"),
            ("Bearer token", "token"),
            ("Bearer $ecret", "$ecret"),
            ("Bearer abc:def", "def"),
            ('{\n  "authorization":\n    "Basic YTpi"\n}', "YTpi"),
            ("Cookie:\r\n  SID=31d4d96e407aad42", "31d4d96e407aad42"),
            ('{"authorization":"Digest username=\\"alice\\", response=\\"6629fae4\\""}', "6629fae4"),
            ("{'cookie': 'SID=it\\'s-31d4d96e'}", "31d4d96e"),
            ('\\"authorization\\": \\"Digest username=\\\\\\"a\\\\\\", response=\\\\\\"cafe1234\\\\\\"\\"', "cafe1234"),
            (
                'curl -H "Authorization: Digest username=\\"alice\\", response=\\"deadbeef\\"" https://h',
                "deadbeef",
            ),
        ],
    )
    def test_the_credential_is_redacted(self, text, secret):
        out = s.scrub(text)
        assert secret not in out
        assert R in out

    def test_the_value_is_withheld_to_the_end_of_the_line(self):
        # Decision: quoting is not read, so no quoting shape can end the value
        # early. A one-line record loses the rest of the line after the header.
        assert s.scrub("Authorization: Basic YTpi") == "Authorization: " + R
        assert s.scrub("headers={'authorization': 'Basic YTpi'} done") == "headers={'authorization': " + R
        assert s.scrub('curl -H "Cookie: SID=abc" url') == 'curl -H "Cookie: ' + R
        assert s.scrub("Cookie: a=b\nnext line") == "Cookie: " + R + "\nnext line"

    @pytest.mark.parametrize(
        "text",
        [
            "authorization is checked by the gateway",
            "set an Authorization header",
            "cookies: 3 stored",
            "bearer_token() returns the configured value",
        ],
    )
    def test_prose_is_kept(self, text):
        assert s.scrub(text) == text

    def test_the_word_after_bearer_is_always_withheld(self):
        # Decision: a configured bearer secret is any non-empty ASCII value, so
        # no rule can tell "Bearer token" the credential from "Bearer token"
        # the prose. Prose that names a bearer loses one word.
        assert s.scrub("Bearer tokens are documented") == "Bearer " + R + " are documented"
        assert s.scrub('\\"b\\": \\"Bearer abc\\"').endswith("Bearer " + R + '\\"')

    @pytest.mark.parametrize(
        "shape",
        [
            "Bearer " * 20000,
            "Authorization: " + " " * 40000 + "x",
            ("authorization: Basic " + "A" * 7 + "\n") * 6000,
            '\\"cookie\\": \\"' + "a\\x" * 20000,
            "Cookie: " + '"' * 40000,
        ],
    )
    def test_header_shapes_complete_promptly(self, shape):
        import time

        start = time.perf_counter()
        s.scrub(shape)
        assert time.perf_counter() - start < 5.0


class TestQuotedKeyCredentials:
    """A credential label as a QUOTED key: a JSON member, a dict repr, or an
    escaped key in a serialized string. The label patterns need the separator
    right after the label, so the key's closing quote let these values through
    whole (measured 2026-10-28: ``{"api_key": "..."}`` came back unchanged).
    The value follows the header rule: the rest of the line is withheld and
    quoting is not read, because a parsed value grammar ended early on the
    shapes in ``test_no_quoting_shape_ends_the_value_early``."""

    SECRET = "q7Lm2Xp9Rt4"  # pragma: allowlist secret

    @pytest.mark.parametrize(
        "template",
        [
            '{"api_key": "%s"}',
            '{"access_token":"%s"}',
            '{"secret_key": "%s", "region": "eu"}',
            '{"private_key": "%s"}',
            '{"password": "%s"}',
            '{"passphrase": "%s"}',
            "{'password': '%s'}",
            "{'api_key': '%s'}",
            '"{\\"api_key\\": \\"%s\\"}"',
            '{\n  "auth_token":\n    "%s"\n}',
            '{"API_KEY": "%s"}',
            '{"password" : "%s"}',
            '{"OPENAI_API_KEY": "%s"}',
            '{"DB_PASSWORD": "%s"}',
            '{"x-api-key": "%s"}',
            '{"client_secret": "%s"}',
            '{"secret": "%s"}',
            '{"token": "%s"}',
            '{"id_token": "%s"}',
            '{"passwd": "%s"}',
            '{"pin": %s}',
            '{"a_b_c_d_e_f_api_key": "%s"}',
            '{"dbpassword": "%s"}',
            '{"mysecret": "%s"}',
            '{"userPassword": "%s"}',
            '{"aws.secret_access_key": "%s"}',
            '{"_secret": "%s"}',
            '{"password"' + " " * 65 + ': "%s"}',
            "\\\\\\\\\\\\\\\"password\\\\\\\\\\\\\\\": \\\\\\\\\\\\\\\"%s\\\\\\\\\\\\\\\"",
        ],
    )
    def test_the_value_is_redacted(self, template):
        out = s.scrub(template % self.SECRET)
        assert self.SECRET not in out
        assert R in out

    @pytest.mark.parametrize(
        "template",
        [
            '{"password": "it\'s a %s pass"}',
            "{'password': 'say \"hi\" %s'}",
            '{"password": "ab\\"cd %s"}',
            "{'password': b'%s'}",
            "{'password': u'%s'}",
            '{"password"\n: "%s"}',
            '{"password":\n\n"%s"}',
            '{"password": ["%s"]}',
            '{"password": "pre" + "%s"}',
            '\\\\"password\\\\": \\\\"%s\\\\"',
            '{"password": \u201c%s secret\u201d}',
        ],
    )
    def test_no_quoting_shape_ends_the_value_early(self, template):
        assert self.SECRET not in s.scrub(template % self.SECRET)

    @pytest.mark.parametrize(
        "template",
        [
            '{"password": [\n "%s"\n]}',
            '{"password": {\n  "v": "%s"\n}}',
            '{"api_key":\n  [\n    "%s"\n  ]\n}',
            '{"password": ["a",\n "%s"]}',
            '{"password": {\n  "inner": {\n    "x": 1\n  },\n  "v": "%s"\n}}',
        ],
    )
    def test_a_structured_value_is_withheld_until_its_brackets_balance(self, template):
        assert self.SECRET not in s.scrub(template % self.SECRET)

    def test_withholding_ends_at_the_line_that_balances(self):
        text = '{"password": [\n  "' + self.SECRET + '"\n],\n"next": 1}\nkeep this line'
        assert s.scrub(text) == '{"password": ' + R + '\n"next": 1}\nkeep this line'

    def test_an_unbalanced_value_is_withheld_to_the_scan_limit(self):
        tail = "".join(f"line {i}\n" for i in range(400))
        out = s.scrub('{"password": [\n' + tail)
        assert "line 254" not in out and "line 399" in out

    def test_the_rest_of_the_line_is_withheld(self):
        # Decision (the header rule): quoting is not read, so a one-line record
        # loses the rest of its line after a credential key. The next line stays.
        text = '{"api_key": "' + self.SECRET + '", "n": 1}\nnext line'
        assert s.scrub(text) == '{"api_key": ' + R + "\nnext line"

    @pytest.mark.parametrize(
        "text",
        [
            '{"pin_count": 5, "password_policy": "strict"}',
            '{"api": "v1", "key": "k1", "token_count": 12}',
            '{"keyboard": "us", "spinner": "dots"}',
            '{"spin": 3, "bypass": true, "max_tokens": 512}',
            'the "api_key" field is documented below',
            '{"secretary": "x", "passwords_rotated": 3, "compass": "n"}',
        ],
    )
    def test_lookalike_keys_are_kept(self, text):
        assert s.scrub(text) == text

    def test_an_undelimited_short_label_is_the_stated_residual(self):
        # Only the long labels take an undelimited prefix: for pass / pin / key /
        # token it would also admit "bypass", "compass" and "spin".
        assert self.SECRET in s.scrub('{"dbpass": "' + self.SECRET + '"}')

    @pytest.mark.parametrize(
        "unit",
        [
            '"password":',
            "'pin' ",
            '"a_b_c_d_api_key"\\\\\\"',
            '"api_key"   \n',
            '"x-',
            '"password": [\n',
            '"password":' + " " * 40 + "\n",
            '"zzzzzzzz' + "a" * 60,
        ],
    )
    def test_quoted_key_shapes_scale_linearly(self, unit):
        import time

        def cost(n, runs=3):
            # Best of three. The assertion is about the algorithm's growth, not
            # the runner: in the 82k-test CI process one sample was measured at
            # 2.5 s against 1.1 s locally, while the same unit scaled 2.00x per
            # 2x input up to 8.3 MB on an idle machine. A stalled sample in
            # either direction must not decide the verdict.
            best = float("inf")
            for _ in range(runs):
                start = time.perf_counter()
                s.scrub(unit * n)
                best = min(best, time.perf_counter() - start)
            return best

        small, large = cost(10000), cost(40000)
        assert large < 5.0
        assert large < 12 * max(small, 0.002), f"4x input took {large / max(small, 1e-9):.1f}x"

    def test_a_long_whitespace_tail_does_not_backtrack_through_the_gap(self):
        # A value pattern that could start on whitespace competed with the
        # 256-wide gap for every space: measured 3.8 s for this input, against
        # 0.05 s with the value starting at a non-space (84x).
        import time

        text = ('"password":' + " " * 300 + "\n") * 2000
        start = time.perf_counter()
        s._redact_quoted_key_values(text)
        assert time.perf_counter() - start < 1.0

    @pytest.mark.parametrize(
        "template",
        [
            '{"password": ["x}", \n"%s"]}',
            '{"password": ["a]", "b"\n, "%s"]}',
            '{"password": {"hint": "}"\n, "v":"%s"}}',
            '{"password": ["it\'s ]"\n,"%s"]}',
            "{'password': ['say \"]\"',\n'%s']}",
            '{"password": ["a\\"]", \n"%s"]}',
        ],
    )
    def test_brackets_inside_strings_do_not_end_the_structure(self, template):
        # Found by review: counting the string's ``}`` read the value as closed
        # on its first line, and the next line leaked.
        assert self.SECRET not in s.scrub(template % self.SECRET)

    def test_a_bracket_inside_a_string_does_not_open_a_structure(self):
        text = '{"token": "ab{"\n' + "".join(f'{{"n": {i}}}\n' for i in range(300))
        assert s.scrub(text).count('"n"') == 300

    def test_crlf_line_endings_survive_a_withheld_span(self):
        out = s.scrub('{"password": [\r\n"' + self.SECRET + '"\r\n]}\r\nafter')
        assert out == '{"password": ' + R + "\r\nafter"

    def test_the_text_around_a_span_is_kept_exactly(self):
        assert s.scrub('x{"api_key": [\n"a"\n]}y\nz') == 'x{"api_key": ' + R + "\nz"
        assert s.scrub('{"api_key": [\n"' + self.SECRET + '"') == '{"api_key": ' + R

    def test_a_credential_key_after_a_withheld_span_is_still_withheld(self):
        text = '{"password": [\n"a"\n],\n"api_key": "' + self.SECRET + '"}'
        assert self.SECRET not in s.scrub(text)

    @pytest.mark.parametrize("key", ["secretary", "passphrases", "passwordless", "password_hash", "secret_name"])
    def test_joined_label_lookalikes_are_kept(self, key):
        text = '{"' + key + '": "v1"}'
        assert s.scrub(text) == text


# "label is: value": the word "is" followed by a colon (issue #5322). Invented values.
@pytest.mark.parametrize(
    "text",
    [
        "the password is: hunter2here",
        "password is : hunter2here",
        "my pin is: 4821",
        "the api key is: abcdefgh12345678",
        "access token is:abcdefgh12345678",
    ],
)
def test_label_is_colon_value_is_redacted(text):
    out = s.scrub(text)
    assert "[REDACTED]" in out and "hunter2here" not in out and "abcdefgh12345678" not in out
    assert "4821" not in out


@pytest.mark.parametrize("text", ["this is: fine", "the password policy is strict"])
def test_prose_with_is_colon_is_kept(text):
    assert s.scrub(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "pin is: password: hunter2here",
        "pin: password: hunter2here",
        "pass is: pwd= hunter2here",
        "password is= hunter2here",
        "pin is: password is hunter2here",
        "the secret key is: secret_access_key = hunter2hereAAAAAAAAAA",
        "api key is: secret-access-key: hunter2hereAAAAAAAAAA",
    ],
)
def test_a_label_is_never_taken_as_the_value_of_another(text):
    out = s.scrub(text)
    assert "hunter2here" not in out and "[REDACTED]" in out


@pytest.mark.parametrize("text", ["password: pin=123", "password: password:abc"])
def test_a_nested_label_with_a_short_value_stays_redacted(text):
    # Taking the nested label into the value never redacts less than before.
    assert s.scrub(text).endswith("[REDACTED]")


def test_a_long_run_of_labels_stays_linear():
    start = time.perf_counter()
    s.scrub("pin is: " * 25_000)
    s.scrub("api key is: " * 25_000)
    assert time.perf_counter() - start < 5


def test_a_long_run_of_bare_labels_stays_linear():
    start = time.perf_counter()
    s.scrub("secret: abcdefgh12345678 " * 25_000)
    s.scrub("the secret is abcdefgh12345678 " * 20_000)
    assert time.perf_counter() - start < 5


def test_assignments_that_share_one_value_run_stay_linear():
    # Two or more assignments in ONE contiguous run: "=" and "/" are in the
    # value alphabet, so the joined record is a single run and every label
    # inside it starts another match. A greedy value floor re-scans the rest
    # of that run per label, which is quadratic (measured 10.6 s on an 80 KB
    # record before the floor was pinned to its exact count).
    shape = "token=abcdefgh/" * 10_000
    start = time.perf_counter()
    out = s.scrub(shape)
    assert time.perf_counter() - start < 5
    assert "abcdefgh" not in out
    assert out.count("[REDACTED]") == 1


# A bare "secret" or "token" label (issue #5395). The two label groups above keep
# their vocabulary; these carry their own grammar, so prose survives.
@pytest.mark.parametrize(
    "text",
    [
        "the secret is: hunter2here",
        "secret: hunter2here",
        "token is: abcdefgh12345678wxyz",
        "secret = hunter2here",
        "token: hunter2here123456",
        "the secret is: hunter2here and then some",
    ],
)
def test_a_bare_secret_or_token_label_redacts_its_value(text):
    out = s.scrub(text)
    assert "[REDACTED]" in out
    assert "hunter2here" not in out and "abcdefgh12345678wxyz" not in out


@pytest.mark.parametrize(
    "text",
    [
        "the secret is consistency",
        "a token of thanks",
        "the token is generated automatically",
        "secret sauce recipe",
        "the token expiry is 86400s",
        "this is: fine",
    ],
)
def test_a_bare_secret_or_token_label_leaves_prose_alone(text):
    assert s.scrub(text) == text


@pytest.mark.parametrize(
    "text",
    ["GH_TOKEN: opaquevalue123456789", "__TOKEN: opaquevalue123456789"],
)
def test_a_longer_name_ending_in_token_keeps_its_colon_form(text):
    # The bare-label anchor rejects a preceding underscore: these are env labels,
    # whose colon form is prose by the label fixtures, and must stay that way.
    assert s.scrub(text) == text



@pytest.mark.parametrize(
    "text",
    [
        "password: pin: pin: pin: pin: hunter2here",
        "password: password: password: password: password: hunter2here",
        "api key: password: hunter2here!rest",
        "api key: password: hunter2@here",
    ],
)
def test_every_link_of_a_label_chain_is_redacted(text):
    out = s.scrub(text)
    assert "hunter2" not in out and "rest" not in out and "here" not in out


def test_a_long_joined_name_stays_linear():
    start = time.perf_counter()
    s.scrub("password: " + "pin_" * 25_000 + "x")
    assert time.perf_counter() - start < 5



# Redaction the ordered rules make because an earlier rule ran first (a placeholder
# a later label can follow, a quote a header ate, a bracket count a header changed).
# The "label is: value" spans are joined to the rules' own spans, never replace them.
@pytest.mark.parametrize(
    "text",
    [
        "AKIAABCDEFGHIJKLMNOPpassword=hunter2hereZZ",
        "ASIAABCDEFGHIJKLMNOPpin=hunter2hereZZ",
        '{"password": ["authorization: abc"],\n  "note": "hunter2hereZZ"\n}',
        "'pwd': [Bearer x]y\nhunter2hereZZ\n]",
        'pwd="ab authorization: x"y\nhunter2hereZZ\n"',
        'API_KEY="ab cookie: x"y\nhunter2hereZZ\n"',
        "pwd: password is\nabcdefgh/DB_PASSWORD=x;hunter2hereZZ",
    ],
)
def test_what_the_ordered_rules_redact_is_never_lost(text):
    assert "hunter2hereZZ" not in s.scrub(text)


@pytest.mark.parametrize(
    "unit", ["pin:", "pass=abcd&", "pin: ", "pin:'", "pin is: ", "api key is: ", "PASSWORD=abcdefg "]
)
def test_a_long_run_of_labels_is_linear_for_every_rule(unit):
    start = time.perf_counter()
    s.scrub(unit * (200_000 // len(unit)))
    assert time.perf_counter() - start < 5


class TestLabelIsColonFromContributor:
    """Ported from #5330 (by Beehtrix): ``label is: value`` cut like ``label is value``,
    on one line, and through a nested label that has its own assignment."""

    @pytest.mark.parametrize("text", ["the password is: hunter2here", "the password is : hunter2here"])
    def test_password_arm_cuts_is_colon(self, text):
        out = s.scrub(text)
        assert "hunter2here" not in out
        assert R in out

    @pytest.mark.parametrize("sep", ["is:", "is :"])
    def test_token_arm_cuts_is_colon(self, sep):
        out = s.scrub(f"the api_key {sep} abcdefghij0123456789")
        assert "abcdefghij0123456789" not in out

    def test_token_is_colon_does_not_cross_newline(self):
        out = s.scrub("api_key is:\nsecret_access_key: abcdefghij0123456789")
        assert "abcdefghij0123456789" not in out

    def test_password_is_colon_does_not_cross_newline(self):
        out = s.scrub("password is:\npassword: hunter2here")
        assert "hunter2here" not in out

    @pytest.mark.parametrize("sep", ["is:", "is :", "is: "])
    def test_token_is_colon_then_next_label_same_line(self, sep):
        out = s.scrub(f"api_key {sep} secret_access_key: abcdefghij0123456789")
        assert "abcdefghij0123456789" not in out

    @pytest.mark.parametrize("sep", ["is:", "is :"])
    def test_password_is_colon_then_next_label_same_line(self, sep):
        out = s.scrub(f"password {sep} password: hunter2here")
        assert "hunter2here" not in out

    def test_token_is_colon_then_equals_label_same_line(self):
        out = s.scrub("api_key is: password=hunter2here")
        assert "hunter2here" not in out

    def test_password_is_colon_then_is_label(self):
        out = s.scrub("password is: password is hunter2here")
        assert "hunter2here" not in out

    def test_token_is_colon_then_is_label(self):
        out = s.scrub("api_key is: secret_access_key is abcdefghij0123456789")
        assert "abcdefghij0123456789" not in out

    @pytest.mark.parametrize("sep", ["is\n:", "is\r\n=", "is\n\t:"])
    def test_is_separator_does_not_span_newline(self, sep):
        text = f"password {sep} documentation"
        assert s.scrub(text) == text

    @pytest.mark.parametrize("space", ["\xa0", "\x0c", "\x0b", " \t"])
    def test_is_separator_takes_any_space_on_its_line(self, space):
        assert "hunter2here" not in s.scrub(f"password is{space}: hunter2here")


class TestALaterRuleKeyInsideAnEarlierPlaceholder:
    """#5777: an earlier rule's placeholder could swallow the key a later rule needs.

    A password label claims its value up to `;`, so the env rule never saw
    `DB_PASSWORD=` inside that value, and its own wider span (running past the
    `;`) was never found. A connection URL inside a label's value lost its
    password the same way. Once any rule has redacted something, each later rule
    also runs on the text before any rule ran, and those spans are joined.
    """

    V = "Zq9SyntheticValue77"

    @pytest.mark.parametrize(
        "text",
        [
            "pwd: password:abcd/DB_PASSWORD=x;{v}",
            "password: abcd/API_KEY=x,{v}",
            "password=redis://:ab;{v}@host.example",
            "pwd: postgres://user:ab,{v}@host.example/db",
            "pwd: a/DB_PASSWORD=x;{v} and SECRET_KEY=y;{v}",
        ],
    )
    def test_the_later_rule_still_redacts(self, text):
        out = s.scrub(text.format(v=self.V))
        assert self.V not in out, out

    def test_a_non_secret_env_key_stays_visible(self):
        """CONTROL: the env rule's secret-key hint is still the only filter."""
        out = s.scrub("password: abcd/PATH=x;keepme")
        assert "keepme" in out, out

    def test_a_substring_hint_costs_the_next_word(self):
        """Known cost, pinned: the hint is a substring match, so AUTHOR_NAME counts
        as a secret key and its value runs through `;` to the next space, exactly
        as it already did on a standalone line."""
        assert "keep" not in s.scrub("AUTHOR_NAME=x;keep")
        assert "keep" not in s.scrub("password: abcd/AUTHOR_NAME=x;keep")

    def test_the_original_text_pass_waits_for_a_redaction(self, monkeypatch):
        """Before any rule redacts, the chained text IS the original, so the extra
        pass is skipped: a secret-free input pays for one pass, not two."""
        calls = []

        def spy(rule, idx):
            def run(t):
                calls.append((idx, t))
                return rule(t)

            return run

        rules = tuple(spy(r, i) for i, r in enumerate(s._RULES))
        monkeypatch.setattr(s, "_RULES", rules)
        s.scrub("plain words, nothing secret here at all")
        assert len(calls) == len(rules), calls

    def test_never_less_than_the_chain_alone(self):
        """Seeded property: the join only adds spans, so every value the chained
        rules redact stays redacted."""
        import random

        def chain_only(text):
            done = s._Redactions(text)
            for rule in s._RULES:
                done.replace(rule(done.text))
            return s._replaced(text, s._merged(done.spans + s._label_value_spans(text)))[0]

        rng = random.Random(5777)
        pieces = [
            "password: {v}",
            "API_KEY={v}",
            "Authorization: Bearer {v}",
            '"secret": "{v}"',
            "https://u:{v}@h.example/p",
            "pwd: abcd/DB_PASSWORD=x;{v}",
            "token={v}",
            "hello",
        ]
        for n in range(2000):
            vals = [f"Zq{n}x{i}SynthValue" for i in range(3)]
            parts = [rng.choice(pieces).format(v=v) for v in vals]
            text = rng.choice([" ", ";", "\n", "&", "/"]).join(parts)
            before, after = chain_only(text), s.scrub(text)
            for v in vals:
                assert not (v not in before and v in after), (text, before, after)
class TestTheExtraPassStaysOnTheLinesARedactionTouched:
    """#5798 round 1 (Devin): on the whole original text, a rule that can match across
    lines (header, quoted key, env) ran from a quoted field name and a bracket inside a
    log message over every later record. The extra pass now reads only touched lines.
    Quoted-key continuation is anchored to a key overlapped by an earlier redaction
    and may read only that line and its immediate successor."""

    DEVIN = (
        '{"level":"error","authorization":"Bearer x","msg":"expected \\"token\\": [ at start"}\n'
        '{"msg":"database connection refused"}\n'
        '{"msg":"process exited","code":1}'
    )

    def test_records_after_a_quoted_key_and_bracket_survive(self):
        out = s.scrub(self.DEVIN)
        assert "database connection refused" in out, out
        assert "process exited" in out, out

    @pytest.mark.parametrize(
        "text",
        [
            'Authorization: denied, expected "token": [ at start\nkeep line two\nkeep line three',
            'Cookie: x API_KEY="\nkeep line two\nkeep line three" tail',
            "sk-abcdefghijklmnopqrstuv-cookie:\nkeep line two",
        ],
    )
    def test_a_line_no_rule_redacts_keeps_its_text(self, text):
        out = s.scrub(text)
        assert "keep line two" in out, out

    def test_a_value_on_the_next_line_is_redacted(self):
        """#5827: a quoted credential key touched by a header redaction continues."""
        v = "Zq9SyntheticValue77"
        clean_tail = '\n{"msg":"clean one"}\n{"msg":"clean two"}'
        out = s.scrub('Cookie: sid=1; {"password": [\n"' + v + '"]' + clean_tail)
        assert v not in out
        assert R in out
        assert out.endswith(clean_tail)

    @pytest.mark.parametrize("newline", ["\n", "\r\n"])
    @pytest.mark.parametrize(
        ("opener", "value", "secret"),
        [
            ("[", '"Zq9ArrayValue77"]', "Zq9ArrayValue77"),
            ("{", '"field":"Zq9ObjectValue77"}', "Zq9ObjectValue77"),
        ],
    )
    def test_container_continuation_redacts_only_through_its_close(
        self, newline, opener, value, secret
    ):
        clean_tail = newline + '{"msg":"clean one"}' + newline + '{"msg":"clean two"}'
        text = (
            'Cookie: sid=1; {"password": '
            + opener
            + newline
            + value
            + ',"tail":"keep"'
            + clean_tail
        )
        out = s.scrub(text)
        assert secret not in out
        assert R in out
        assert ',"tail":"keep"' in out
        assert out.endswith(clean_tail)

    @pytest.mark.parametrize("newline", ["\n", "\r\n"])
    def test_empty_first_line_scalar_continues_without_claiming_later_records(self, newline):
        secret = "Zq9ScalarValue77"
        clean_tail = newline + '{"msg":"clean one"}' + newline + '{"msg":"clean two"}'
        out = s.scrub(
            'Cookie: sid=1; {"password":' + newline + '"' + secret + '"' + clean_tail
        )
        assert secret not in out
        assert R in out
        assert out.endswith(clean_tail)

    def test_malformed_container_redacts_quoted_immediate_value(self):
        secret = "Zq9MalformedValue77"
        clean_tail = '\n{"msg":"clean record"}'
        out = s.scrub(
            'Cookie: sid=1; {"password": [\n"' + secret + '"}' + clean_tail
        )
        assert secret not in out
        assert out.endswith(clean_tail)

    def test_unrelated_object_successor_is_preserved_after_unclosed_array(self):
        clean = '{"msg":"unrelated clean record"}'
        out = s.scrub('Cookie: sid=1; {"password": [\n' + clean)
        assert clean in out

    def test_recovery_key_must_overlap_an_earlier_redaction(self):
        line = 'prefix {"password": ['
        next_line = '"Zq9UnanchoredValue77"]'
        spans = [(0, len("prefix"))]
        out = s._quoted_key_continuations(
            0, line, len(line) + 1, next_line, spans, [0]
        )
        assert out == []

    @pytest.mark.parametrize("newline", ["\n", "\r\n"])
    @pytest.mark.parametrize(
        ("first_line", "second_line"),
        [
            ('Cookie: sid=1; {"password":', "Zq9SyntheticValue77"),
            ('Cookie: sid=1; {"password"=', '"Zq9SyntheticValue77"'),
            ('Cookie: sid=1; {"password": [{"field":', '"Zq9SyntheticValue77"}]}'),
        ],
        ids=["unquoted-scalar", "equals-separator", "compound-structure"],
    )
    def test_additional_next_line_shapes(self, newline, first_line, second_line):
        clean_tail = newline + '{"msg":"clean record"}'
        out = s.scrub(first_line + newline + second_line + clean_tail)
        assert "Zq9SyntheticValue77" not in out
        assert out.endswith(clean_tail)

    @pytest.mark.parametrize(
        "successor",
        ['{"msg":"unrelated clean record"}', "INFO service started"],
    )
    def test_empty_first_line_preserves_unrelated_record(self, successor):
        out = s.scrub('Cookie: sid=1; {"password":\n' + successor)
        assert out.endswith(successor)

    def test_ambiguous_quoted_successor_prefers_redaction(self):
        successor = '"service started"'
        clean_tail = '\n{"msg":"unrelated clean record"}'
        out = s.scrub('Cookie: sid=1; {"password": [\n' + successor + clean_tail)
        assert successor not in out
        assert out.endswith(clean_tail)

    def test_recovery_does_not_claim_a_key_on_the_successor(self):
        line = "prefix:"
        next_line = '"password": "Zq9SuccessorValue77"'
        next_start = len(line) + 1
        spans = [(0, len(line)), (next_start, next_start + len('"password"'))]
        out = s._quoted_key_continuations(
            0, line, next_start, next_line, spans,
            [a for a, _ in spans],
        )
        assert out == []

    def test_continuation_recovery_preserves_the_complete_clean_tail(self):
        clean_tail = '{"msg":"clean"}\n' * 20_000
        out = s.scrub(
            'Cookie: sid=1; {"password": [\n"Zq9TailValue77"]\n' + clean_tail
        )
        assert "Zq9TailValue77" not in out
        assert out.endswith(clean_tail)

    def test_recovery_with_many_redaction_spans_stays_bounded(self, monkeypatch):
        records = [
            f'Cookie: sid=1; {{"password": [\n"Zq{n}SyntheticValue77"]}}'
            for n in range(1_000)
        ]
        reads = 0
        budget = 0
        calls = 0

        class CountedSequence:
            def __init__(self, values):
                self.values = values

            def __len__(self):
                return len(self.values)

            def __getitem__(self, index):
                nonlocal reads
                reads += 1
                return self.values[index]

        original = s._quoted_key_continuations

        def counted(line_start, line, next_start, next_line, spans, span_starts):
            nonlocal calls, budget
            calls += 1
            budget += len(spans).bit_length() + 6
            return original(
                line_start, line, next_start, next_line,
                CountedSequence(spans), CountedSequence(span_starts),
            )

        monkeypatch.setattr(s, "_quoted_key_continuations", counted)
        out = s.scrub("\n".join(records))

        assert "SyntheticValue77" not in out
        assert out.count("Cookie: ") == len(records)
        assert len(records) <= calls <= 2 * len(records)
        assert 0 < reads <= budget

    def test_recovery_checks_many_keys_in_one_scan(self, monkeypatch):
        count = 1_000
        line = (
            "Cookie: sid=1; {"
            + ",".join(f'"token":"Zq{n}InlineValue77"' for n in range(count))
            + ',"password":'
        )
        next_line = '"Zq9SuccessorValue77"}'
        matches = 0
        scanned = 0
        original = s._QUOTED_KEY_CONTINUATION_PATTERN

        class CountedPattern:
            def finditer(self, value):
                nonlocal matches, scanned
                scanned += len(value)
                for match in original.finditer(value):
                    matches += 1
                    yield match

        monkeypatch.setattr(
            s, "_QUOTED_KEY_CONTINUATION_PATTERN", CountedPattern()
        )

        spans = s._quoted_key_continuations(
            0, line, len(line) + 1, next_line, [(0, len(line))], [0]
        )

        assert matches == count + 1
        assert scanned == len(line)
        assert spans == [(len(line) + 1, len(line) + len(next_line))]

        out = s.scrub(line + "\n" + next_line)
        assert "InlineValue77" not in out
        assert "Zq9SuccessorValue77" not in out
        assert out.startswith("Cookie: ")

    def test_nested_container_keys_share_one_boundary_scan(self, monkeypatch):
        count = 1_000
        line = "Cookie: sid=1; " + '{"token": [' * count
        next_line = '"Zq9NestedValue77"' + "]}" * count
        calls = []
        original = s._structured_continuation_closes

        def counted(first, second, candidates):
            calls.append((len(first) + len(second), len(candidates)))
            return original(first, second, candidates)

        monkeypatch.setattr(s, "_structured_continuation_closes", counted)

        spans = s._quoted_key_continuations(
            0, line, len(line) + 1, next_line, [(0, len(line))], [0]
        )

        assert calls == [(len(line) + len(next_line), count)]
        assert len(spans) == count
        assert max(end for _, end in spans) == len(line) + len(next_line)

    def test_multiple_keys_recover_container_successor(self):
        out = s.scrub(
            'Cookie: sid=1; {"token":"Zq9FirstValue11","password": [\n'
            '"Zq9SecondValue22"],"status":"ready"}'
        )
        assert "Zq9FirstValue11" not in out
        assert "Zq9SecondValue22" not in out
        assert ',"status":"ready"}' in out

    @pytest.mark.parametrize("first_line", [
        'Cookie: sid=1; {"password":',
        'Cookie: sid=1; {"token":"Zq9FirstValue11","password":',
    ])
    def test_recovery_checks_every_quoted_key(self, first_line):
        out = s.scrub(first_line + '\n"Zq9SecondValue22"}')
        assert "Zq9FirstValue11" not in out
        assert "Zq9SecondValue22" not in out

    def test_recovery_preserves_scalar_sibling_field(self):
        out = s.scrub(
            'Cookie: sid=1; {"password":\n'
            '"Zq9SyntheticValue77", "status": "ready"}'
        )
        assert "Zq9SyntheticValue77" not in out
        assert ', "status": "ready"}' in out

    def test_recovery_respects_escaped_scalar_quotes(self):
        out = s.scrub(
            'Cookie: sid=1; {"password":\n'
            '"Zq9SyntheticValue77\\"Zq9EscapedTail77", "status": "ready"}'
        )
        assert "Zq9SyntheticValue77" not in out
        assert "Zq9EscapedTail77" not in out
        assert ', "status": "ready"}' in out

    def test_recovery_preserves_unrelated_bracket_diagnostic(self):
        out = s.scrub(
            'Authorization: expected "token": [ at start\n'
            'INFO expected ] after header'
        )
        assert out.endswith("\nINFO expected ] after header")


    @pytest.mark.parametrize("newline", ["\n", "\r\n"])
    @pytest.mark.parametrize(
        ("first_line", "second_line", "suffix"),
        [
            (
                r'Cookie: sid=1; {\"password\": [',
                r'\"ZqEscapedValue77\"]}',
                "}",
            ),
            (
                r'Cookie: sid=1; {\"password\":',
                r'\"ZqEscapedValue77\", \"status\": \"ready\"}',
                r', \"status\": \"ready\"}',
            ),
            (
                r'Cookie: sid=1; {\"password\": [{\"field\":',
                r'\"ZqEscapedValue77\"}]}',
                "}",
            ),
            (
                r'Cookie: sid=1; {\"password\":',
                r'\"ZqEscapedValue77\\\"ZqEscapedTail77\", \"status\": \"ready\"}',
                r', \"status\": \"ready\"}',
            ),
        ],
        ids=["array", "scalar", "compound", "escaped-inner-quote"],
    )
    def test_recovery_handles_escaped_delimiters(
        self, newline, first_line, second_line, suffix
    ):
        clean_tail = newline + '{"msg":"clean record"}'
        out = s.scrub(first_line + newline + second_line + clean_tail)

        assert "ZqEscapedValue77" not in out
        assert "ZqEscapedTail77" not in out
        assert out.startswith("Cookie: ")
        assert out.endswith(suffix + clean_tail)

    def test_a_crlf_line_ending_survives(self):
        """The trailing ``\\r`` of a CRLF line is not part of the line the rule reads."""
        text = '{"cookie":"sid=1","msg":"bad \\"secret\\": { here"}\r\nnext line'
        out = s.scrub(text)
        assert out.endswith("\r\nnext line"), out

    def test_a_key_on_a_later_line_of_a_multi_line_placeholder(self):
        """Every line a redaction touches is read, not only its first."""
        v = "Zq9SyntheticValue78"
        assert v not in s.scrub('password = "a\nb SECRET_KEY=x"y;' + v + " tail")
