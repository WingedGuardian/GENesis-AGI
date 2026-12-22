"""Closed, consent-bound input schema for the five-candidate judge screen."""

from dataclasses import replace
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from types import SimpleNamespace

from . import (
    accounting,
    corpus,
    lineage,
    native,
    native_expense,
    pinned,
    run,
    screen,
    study_report,
    transports,
)
from .evidence import Incomplete, canonical, digest, load_json

PROTOCOL = "judge_screen_v1"
CONTRACT_PROTOCOL = "judge_screen_v2"
RESUME_PROTOCOL = "judge_screen_v3"
HOLDOUT_OFFSETS = (5, 10, 15, 20)
PROBE_PROTOCOL = "judge_screen_gateway_probe_v1"
PROBE_CONTINUATION = "judge_screen_gateway_probe_v2"
PROBE_MESSAGE = 'Return just {"relevance":0.75} for this synthetic endpoint identity check.'
CANDIDATES = {
    "qwen/qwen3.8-flash": "alibaba/us-east-1",
    "z-ai/glm-5.3-flash": "z-ai/fp8",
    "xiaomi/mimo-v2.6-pro": "xiaomi/fp8",
    "z-ai/glm-5.3": "z-ai/fp8",
    native_expense.PRO: native.NAMESPACE,
}
MAX_NEW_ATTEMPTS = 30 * len(CANDIDATES)
KEYS = {"version", "protocol", "source", "root", "sample_sha256", "admission_sha256",
        "baseline_owner_plan_sha256",
        "max_new_attempts", "combined_allowance", "manifests", "histories", "expense_evidence",
        "price_evidence", "receipt_evidence", "probe_authority", "financial_promise"}


def valid_authority(refs, fields):
    return (isinstance(refs, dict) and set(refs) == fields
            and all(isinstance(ref, dict) and set(ref) == {"path", "sha256"} for ref in refs.values()))


def configuration(plan):
    if not isinstance(plan, dict) or type(plan.get("version")) is not int:
        raise Incomplete("invalid or stale judge screen plan")
    if plan["version"] >= 2:
        required, protocol = KEYS | {"prior_screen", "holdout_offset"}, CONTRACT_PROTOCOL
        authority = plan.get("prior_screen")
        offset = plan.get("holdout_offset")
        if (type(offset) is not int or offset not in HOLDOUT_OFFSETS
                or not valid_authority(authority, {"plan", "decision", "owner"})):
            raise Incomplete("invalid judge screen holdout or prior-screen authority")
    else:
        required, protocol = KEYS, PROTOCOL
    if plan["version"] == 3:
        required, protocol = required | {"interrupted_screen"}, RESUME_PROTOCOL
    maximum = plan.get("max_new_attempts")
    if (set(plan) != required or plan["version"] not in (1, 2, 3) or plan["protocol"] != protocol
            or type(maximum) is not int or not 0 < maximum <= MAX_NEW_ATTEMPTS
            or (plan["version"] != 3 and maximum != MAX_NEW_ATTEMPTS)
            or plan["financial_promise"] != "operating_budget_with_overrun_risk"
            or plan["source"] != study_report.source_identity()
            or not lineage.is_hash(plan["baseline_owner_plan_sha256"])
            or not isinstance(plan["root"], str) or not Path(plan["root"]).is_absolute()
            or not isinstance(plan["manifests"], dict) or set(plan["manifests"]) != set(CANDIDATES)
            or not isinstance(plan["histories"], list) or not plan["histories"]
            or not isinstance(plan["expense_evidence"], list)
            or not isinstance(plan["price_evidence"], dict) or set(plan["price_evidence"]) != set(CANDIDATES)):
        raise Incomplete("invalid or stale judge screen plan")
    if (not isinstance(plan["receipt_evidence"], dict)
            or not set(plan["receipt_evidence"]) <= set(CANDIDATES) - {native_expense.PRO}):
        raise Incomplete("invalid judge screen receipt evidence census")
    authority = plan["probe_authority"]
    if bool(plan["receipt_evidence"]) != (authority is not None) or (
        authority is not None and not (
            valid_authority(authority, {"plan", "decision"})
            or valid_authority(authority, {"plan", "decision", "owner"}))
    ):
        raise Incomplete("invalid judge screen probe authority references")
    historical_refs = {canonical(ref) for ref in plan["histories"]}
    if any(canonical(ref) not in historical_refs for ref in plan["receipt_evidence"].values()):
        raise Incomplete("judge screen omitted receipt probe costs from its historical census")
    base = pinned.routing()
    providers, params, keys = {}, {}, {}
    for alias, upstream in CANDIDATES.items():
        manifest = plan["manifests"][alias]
        accounting.validate_manifest(manifest)
        binding = manifest["binding"]
        if set(binding) != {"transports"} or set(binding["transports"]) != {alias}:
            raise Incomplete("judge screen transport binding differs")
        identity = binding["transports"][alias]
        selected = transports.select(alias, identity)
        exemplar = native.ALIAS if alias == native_expense.PRO else "openrouter-mimo"
        providers[alias] = replace(base.providers[exemplar], name=alias, model_id=alias, params=None)
        if (selected is not (native if alias == native_expense.PRO else pinned)
                or not lineage.is_hash(identity.get("credential_fingerprint"))
                or pinned.frozen_credential_mode(identity) != "shared_existing"
                or not isinstance(identity.get("provider_identity_evidence"), str)
                or not identity["provider_identity_evidence"].strip()):
            raise Incomplete("judge screen identity evidence missing")
        settings = selected.validate_params(identity["params"])
        control = {"effort": "low"} if alias.startswith("z-ai/") else {"enabled": False}
        if settings["upstream"] != upstream or (
            selected is pinned and any(
                settings[role] != {"temperature": 0.0, "max_tokens": 150 if role == "relevance" else 1000,
                                   "reasoning": control}
                for role in pinned.ROUTES
            )
        ):
            raise Incomplete("judge screen provider or effective settings changed")
        if selected is pinned and not all(isinstance(identity.get(k), str) and identity[k].strip()
                                         for k in ("backend_model", "receipt_model", "receipt_provider")):
            raise Incomplete("judge screen requires exact gateway receipt evidence")
        params[alias] = settings
        keys.setdefault(selected.NAMESPACE, set()).add(identity["credential_fingerprint"])
    if any(len(group) != 1 for group in keys.values()) or len(set.union(*keys.values())) != 2:
        raise Incomplete("judge screen requires one frozen key per service")
    return replace(base, providers=providers), params, sorted(set.union(*keys.values()))


def native_rates(raw):
    """Read the dated first-party tariff table, respecting its model column."""
    from bs4 import BeautifulSoup

    for table in BeautifulSoup(raw, "html.parser").find_all("table"):
        rows = [[cell.get_text(" ", strip=True) for cell in row.find_all("td")]
                for row in table.find_all("tr")]
        if rows and rows[0][:1] == ["MODEL"] and native_expense.PRO in rows[0][1:]:
            break
    else:
        raise Incomplete("native Pro tariff table missing")
    column = rows[0].index(native_expense.PRO) - len(rows[0])
    first = next((i for i, row in enumerate(rows) if row and row[0].startswith("PRICING")), -1)
    if first < 0:
        raise Incomplete("native Pro pricing rows missing")
    data = rows[first:first + 6]
    markers = ("CACHE HIT", "CACHE MISS", "OUTPUT TOKENS")
    result = {"off_peak": {}, "peak": {}}
    for index, (field, marker) in enumerate(zip(native_expense.RATES, markers, strict=True)):
        off_peak, peak = data[index * 2:index * 2 + 2]
        if (marker not in " ".join(off_peak) or "OFF-PEAK" not in off_peak or "PEAK" not in peak
                or any(not row[column].startswith("$") for row in (off_peak, peak))):
            raise Incomplete("native Pro pricing table structure changed")
        result["off_peak"][field] = accounting.currency(off_peak[column][1:])
        result["peak"][field] = accounting.currency(peak[column][1:])
    return result


def rates(alias, binding, frozen):
    if alias == native_expense.PRO:
        tariff = binding["native_tariff"]
        if tariff["pricing_evidence"]["sha256"] != frozen.hash:
            raise Incomplete("native tariff source differs")
        expected = {tier: {k: accounting.currency(v) for k, v in values.items()}
                    for tier, values in tariff["rates"].items()}
        if native_rates(frozen.raw) != expected:
            raise Incomplete("native Pro tariff differs from frozen source")
        peak = tariff["rates"]["peak"]
        in_rate, out_rate = accounting.currency(peak["prompt_cache_miss"]), accounting.currency(peak["completion"])
    else:
        endpoint = load_json(frozen.raw)["models"][alias]["endpoint"]
        if (endpoint["tag"] != CANDIDATES[alias] or endpoint["model_id"] != alias
                or endpoint["provider_name"] != binding["receipt_provider"]
                or endpoint["name"].partition(" | ")[2] != binding["backend_model"]):
            raise Incomplete("gateway price evidence names a different endpoint")
        in_rate = accounting.currency(endpoint["pricing"]["prompt"]) * 1_000_000
        out_rate = accounting.currency(endpoint["pricing"]["completion"]) * 1_000_000
        max_price = binding["params"]["max_price"]
        if (in_rate, out_rate) != (Decimal(str(max_price["prompt"])), Decimal(str(max_price["completion"]))):
            raise Incomplete("gateway price filter differs from frozen rates")
    if min(in_rate, out_rate) <= 0:
        raise Incomplete("judge screen requires positive token rates")
    return in_rate, out_rate


def _probe_policy(plan):
    if not isinstance(plan, dict):
        raise Incomplete("judge screen gateway probe plan invalid")
    continuation = plan.get("protocol") == PROBE_CONTINUATION
    version, protocol = (2, PROBE_CONTINUATION) if continuation else (1, PROBE_PROTOCOL)
    fields = {"version", "protocol", "max_new_attempts", "combined_allowance", "probes", "source", "price_evidence"}
    if continuation:
        fields.add("prior")
    aliases = set(CANDIDATES) - {native_expense.PRO}
    count = len(aliases) - int(continuation)
    if (set(plan) != fields or type(plan["version"]) is not int or plan["version"] != version
            or plan["protocol"] != protocol or type(plan["max_new_attempts"]) is not int
            or plan["max_new_attempts"] != count or not isinstance(plan["probes"], dict)
            or not set(plan["probes"]) <= aliases or len(plan["probes"]) != count):
        raise Incomplete("judge screen gateway probe plan invalid")
    return "wait_404" if continuation else "single"


def verify_probe_plan(plan, pricing):
    policy = _probe_policy(plan)
    directories, charges = set(), []
    for alias, probe in plan["probes"].items():
        if not isinstance(probe, dict) or set(probe) != {"directory", "manifest"}:
            raise Incomplete("judge screen gateway probe plan invalid")
        directory = probe["directory"]
        manifest = probe["manifest"]
        accounting.validate_manifest(manifest)
        attempts = manifest["attempts"]
        if (not isinstance(directory, str) or not Path(directory).is_absolute()
                or directory in directories or len(attempts) != 1
                or attempts[0]["alias"] != alias or attempts[0]["model"] != alias
                or attempts[0]["upstream"] != CANDIDATES[alias]
                or set(manifest["binding"]) != {"admission", "transports"}):
            raise Incomplete("judge screen gateway probe schedule invalid")
        messages = _verify_probe_request(alias, manifest)
        directories.add(directory)
        charge = accounting.currency(attempts[0]["max_charge"])
        binding = manifest["binding"]["transports"][alias]
        if (pinned.frozen_credential_mode(binding) != "shared_existing"
                or pinned.frozen_receipt_policy(binding) != policy
                or pinned.frozen_receipt_policy(attempts[0]) != policy):
            raise Incomplete("judge screen probe requires exact shared-key receipt binding")
        expected = allocation(alias, messages, 150, rates(alias, binding, pricing))
        if charge != expected or charge != accounting.currency(manifest["budget"]):
            raise Incomplete("judge screen gateway probe allocation invalid")
        charges.append(charge)
    if accounting.total(charges) > accounting.currency(plan["combined_allowance"]):
        raise Incomplete("judge screen gateway probe allowance exceeded")
    return accounting.total(charges)


def verify_probe_authority(plan, decision, pricing):
    verify_probe_plan(plan, pricing)
    _verify_consent(plan, decision, plan["protocol"], plan["max_new_attempts"])


def _verify_probe_request(alias, manifest):
    spec, = manifest["attempts"]
    try:
        transports = manifest["binding"]["transports"]
        params = pinned.validate_params(transports[alias]["params"])
        prepared = manifest["binding"]["admission"]["plan"][corpus.RELEVANCE][spec["case_id"]]
        messages = prepared["messages"]
    except (ValueError, TypeError, KeyError):
        raise Incomplete("judge screen gateway probe wire evidence invalid") from None
    if (set(transports) != {alias} or spec.get("contract") != corpus.RELEVANCE
            or spec["endpoint"] != pinned.ENDPOINT + "/chat/completions"
            or spec["generation_namespace"] != pinned.NAMESPACE or params["upstream"] != spec["upstream"]
            or params["relevance"]["max_tokens"] != 150 or spec.get("repetition") != 1
            or messages != [{"role": "user", "content": PROBE_MESSAGE}]
            or spec.get("prompt_hash") != digest(messages)
            or spec["request_hash"] != digest(pinned.request_body(alias, params, corpus.RELEVANCE, messages))):
        raise Incomplete("judge screen gateway probe request changed")
    return messages


def authorized_probe_manifest(alias, plan, decision):
    original = plan["probes"][alias]["manifest"]
    return {**original, "binding": {**original["binding"], "identity_probe": {
        "plan_sha256": digest(plan), "decision_sha256": digest(decision),
    }}}


def verify_gateway_evidence(alias, binding, history, plan, decision):
    """Bind receipt identity to a separate retained one-attempt acquisition."""
    state = history._state
    if history.owner is not None or len(state.attempts) != 1:
        raise Incomplete("judge screen receipt proof must be a standalone one-attempt journal")
    attempt, = state.attempts
    frozen = plan["probes"][alias]
    expected = authorized_probe_manifest(alias, plan, decision)
    if Path(frozen["directory"]) != history.directory or canonical(expected) != canonical(state.manifest):
        raise Incomplete("judge screen receipt proof lacks independent probe provenance")
    row = lineage.eligible_row(state, attempt, history.semantic_manifest)
    if row is None:
        raise Incomplete("judge screen has no verified probe receipt")
    spec = row["spec"]
    observed, = row["observations"]
    probe_binding = state.manifest["binding"]["transports"][alias]
    dispatched = [e for e in history._lines if e["kind"] == "dispatch"]
    fingerprint = binding["credential_fingerprint"]
    policy = "wait_404" if plan["protocol"] == PROBE_CONTINUATION else "single"
    if (pinned.model_identities(spec) != pinned.model_identities(binding)
            or spec["upstream"] != binding["params"]["upstream"]
            or spec["receipt_provider"] != binding["receipt_provider"]
            or spec["credential_fingerprint"] != fingerprint
            or probe_binding.get("credential_fingerprint") != fingerprint
            or pinned.frozen_credential_mode(probe_binding) != "shared_existing"
            or pinned.frozen_receipt_policy(probe_binding) != policy
            or probe_binding["params"]["relevance"] != binding["params"]["relevance"]
            or len(dispatched) != 1 or dispatched[0].get("credential_fingerprint") != fingerprint
            or observed.get("response_headers", {}).get("x-generation-id") != observed["generation_id"]):
        raise Incomplete("retained gateway proof contradicts the receipt pin")


def allocation(alias, messages, output_cap, prices):
    """Reproduce the agreed byte/framing estimate and upward microdollar rounding."""
    input_allowance = ((len(canonical(messages)) + 128) * 115 + 99) // 100
    output_allowance = output_cap + (0 if alias == native_expense.PRO else 2048)
    input_rate, output_rate = prices
    charge = (input_allowance * input_rate + output_allowance * output_rate) / 1_000_000
    return charge.quantize(Decimal("0.000001"), rounding=ROUND_CEILING)


def manifests(plan, checked, cases, config, params, prices):
    from .accounting import reconstruct

    cohort = screen.select(cases, checked, holdout_offset=plan.get("holdout_offset", 0))
    if (screen.sample_digest(cohort) != plan["sample_sha256"]
            or digest(run.admission_identity(checked)) != plan["admission_sha256"]):
        raise Incomplete("judge screen sample or shared admission changed")
    result = {}
    rendered = {name: {} for name in screen.CONTRACTS}
    for row in cohort:
        rendered[row.contract][row.case_id] = checked["plan"][row.contract][row.case_id]
    for alias in CANDIDATES:
        original = plan["manifests"][alias]
        expected = []
        for row in cohort:
            prepared = checked["plan"][row.contract][row.case_id]
            profile = transports.select(alias, original["binding"]["transports"][alias], config=config)
            body = profile.request_body(alias, params[alias], row.contract, prepared["messages"])
            expected.append((row.contract, checked["versions"][row.contract], row.case_id, 1,
                             row.prompt_hash, digest(body),
                             allocation(alias, prepared["messages"], body["max_tokens"], prices[alias])))
        attempts = original["attempts"]
        binding = original["binding"]["transports"][alias]
        if any(row.get(field) != binding.get(field) for row in attempts
               for field in ("receipt_provider", "provider_identity_evidence")):
            raise Incomplete("judge screen receipt authority differs across attempts")
        fields = ("contract", "version", "case_id", "repetition", "prompt_hash", "request_hash")
        if ([(*[r.get(k) for k in fields], accounting.currency(r["max_charge"])) for r in attempts] != expected):
            raise Incomplete("judge screen coordinate, wire or allocation changed")
        manifest = {**original, "binding": {**original["binding"], "admission": {"plan": rendered},
                    "study": {"kind": plan["protocol"], "plan_hash": digest(plan), "alias": alias}}}
        state = reconstruct([{"kind": "manifest", "manifest": manifest}])
        # Run exact attempt and binding guards for every arm before key access.
        pinned.PinnedRouter(SimpleNamespace(state=state), alias=alias, params=params[alias],
                            dispatch=False, config=config)
        result[alias] = manifest
    return cohort, result


def verify_consent(plan, consent):
    maximum = plan["max_new_attempts"] if plan["protocol"] == RESUME_PROTOCOL else MAX_NEW_ATTEMPTS
    _verify_consent(plan, consent, plan["protocol"], maximum)


def _verify_consent(plan, consent, protocol, max_attempts):
    expected = {"version": 1, "protocol": protocol, "plan_hash": digest(plan),
                "max_new_attempts": max_attempts, "author": "owner"}
    evidence = consent.get("decision_evidence") if isinstance(consent, dict) else None
    if (not isinstance(evidence, str) or not evidence.strip()
            or canonical({k: v for k, v in consent.items() if k != "decision_evidence"}) != canonical(expected)):
        raise Incomplete("judge screen spending approval missing or changed")
