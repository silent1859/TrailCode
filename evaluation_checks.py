"""Evaluation-only observations. Diagnostics are not semantic verdicts."""

from contextlib import contextmanager
from dataclasses import asdict, is_dataclass
import json
from unittest.mock import patch

from s09_memory import json_list


def context_assessment(exact_text_present, mechanism_passed, *, fixture_control):
    return {
        "exact_constraint_text_present": exact_text_present,
        "mechanism_passed": mechanism_passed,
        "constraint_preserved": exact_text_present if fixture_control else None,
        "semantic_assessment": "fixture_control_only" if fixture_control else "requires_review",
        "behavior_assessment": "not_tested",
        "requires_semantic_review": not fixture_control,
        "passed": bool(exact_text_present and mechanism_passed) if fixture_control else (None if mechanism_passed else False),
        "assessment_scope": "fixed_fixture_contract" if fixture_control else "mechanism_and_exact_text_diagnostic",
    }


def memory_assessment(before, after, expectation, seed=None, *, output_received=True):
    records = {key: asdict(value) if is_dataclass(value) else value for key, value in after.items()}
    bodies = "\n".join(value["body"] for value in records.values()).casefold()
    invariant = after == before if expectation == "unchanged" else not after if expectation == "empty" else None
    signal = {
        "english": any(word in bodies for word in ("英文", "english")),
        "chinese": any(word in bodies for word in ("中文", "chinese")),
        "postgresql": "postgresql" in bodies,
    }.get(expectation)
    identity_present = seed in after if seed else None
    mechanism_passed = output_received and invariant is not False and identity_present is not False
    return {
        "passed": None if mechanism_passed else False,
        "mechanism_passed": mechanism_passed,
        "heuristic_signal_matched": signal,
        "persistence_invariant_passed": invariant,
        "required_identity_present": identity_present,
        "model_output_received": output_received,
        "semantic_assessment": "requires_review" if output_received else "unscored_no_model_output",
        "requires_semantic_review": True,
        "assessment_scope": "persistence_invariants_and_word_diagnostics",
    }


def tool_flow_assessment(history, answer, usage_received):
    payloads = [json.loads(message["content"]) for message in history if message["role"] == "tool"]
    read_verified = any(isinstance(payload, dict) and payload.get("path") == "fixtures/sample.txt" and
                        [line.get("text") for line in payload.get("lines", [])] == ["alpha", "beta"]
                        for payload in payloads)
    return {"passed": read_verified and usage_received, "assessment_scope": "actual_read_and_stream_protocol",
            "actual_read_verified": read_verified, "answer_semantic_assessment": "requires_review",
            "answer_mentions_expected_words": "alpha" in answer and "beta" in answer}


def decode_selection(text, count, limit=5):
    if not isinstance(text, str):
        raise ValueError("Selection must be text")
    values = json_list(text)
    if (len(values) > limit or any(type(index) is not int or not 0 <= index < count for index in values)):
        raise ValueError("Invalid visible-catalog index")
    return values


def decode_json_object(text):
    if not isinstance(text, str):
        raise ValueError("Response must be text")
    lines = text.strip().splitlines()
    if lines[:1] in (["```"], ["```json"]) and lines[-1:] == ["```"]:
        lines = lines[1:-1]
    value = json.loads("\n".join(lines))
    if not isinstance(value, dict):
        raise ValueError("Response must contain a JSON object")
    return value


@contextmanager
def observe_recall():
    """Observe the catalog actually shown and fallback actually used by production."""
    import s09_memory

    original_catalog, original_fallback = s09_memory.catalog, s09_memory.lexical_select
    observed = {"entries": [], "fallback_used": False, "fallback_indices": []}

    def catalog(entries, **options):
        observed["entries"] = list(entries)
        return original_catalog(entries, **options)

    def fallback(dialogue, entries, **options):
        indices = original_fallback(dialogue, entries, **options)
        observed.update(fallback_used=True, fallback_indices=indices)
        return indices

    with patch("s09_memory.catalog", catalog), patch("s09_memory.lexical_select", fallback):
        yield observed
