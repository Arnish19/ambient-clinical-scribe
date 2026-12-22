import json

import pytest

from evaluation.metrics import attribution, coverage, icd_ranking, measure_pipeline, word_errors
from evaluation.run import main


@pytest.mark.parametrize("ref,hyp,expected", [
    ("one two three four", "one too three", (1, 1, 0, 0.5)),
    ("I don’t cough.", "i don't cough", (0, 0, 0, 0)),
    ("one", "one extra", (0, 0, 1, 1)),
    ("", "", (0, 0, 0, 0)),
    ("", "extra", (0, 0, 1, None)),
    ("one", "", (0, 1, 0, 1)),
])
def test_word_errors(ref, hyp, expected):
    result = word_errors(ref, hyp)
    assert tuple(result[key] for key in ("substitutions", "deletions", "insertions", "wer")) == expected


def test_fact_coverage_preserves_label_distinction():
    output = coverage({"negated": "Denies fever", "duration": "Two days"}, ["a", "b", "c"], {
        "a": {"supported": True, "facts": ["negated", "negated"]},
        "b": {"supported": False, "facts": []},
    })
    assert output["supported_expected_facts"] == 1
    assert output["missing_expected_facts"] == 1
    assert output["unsupported_statements"] == 1
    assert output["unlabeled_statements"] == 1


def test_evidence_counts_scope_and_missing_separately():
    current = ("case", "r1")
    result = attribution(current, {"s1"}, [
        [(*current, "s1"), (*current, "unknown")],
        [("other", "r1", "s1"), ("case", "r2", "s1")],
        [],
    ])
    assert result["valid_reference_rate"] == 0.25
    assert result["incorrect_consultation_references"] == 1
    assert result["incorrect_revision_references"] == 1
    assert result["unknown_segment_references"] == 1
    assert result["statements_without_references"] == 1


def test_icd_precision_recall_and_abstention():
    scored = icd_ranking(["X", "Z", "X", "Y"], ["X", "Y"], k=3)
    assert (scored["relevant_retrieved"], scored["precision_at_k"], scored["recall_at_k"]) == (1, 1 / 3, 0.5)
    assert icd_ranking([], [], k=3)["abstained_when_no_code"] is True
    scored = icd_ranking(["X"], [], k=3)
    assert scored["abstained_when_no_code"] is False
    assert scored["recall_at_k"] is None


def test_stage_elapsed_times_measure_the_explicit_pipeline():
    times = iter([100, 100, 110, 111, 131, 132, 162, 164])
    output, latency = measure_pipeline(
        "sample", transcribe=lambda audio: audio + "-transcript",
        generate_soap=lambda transcript: transcript + "-soap", match_icd=lambda soap: soap + "-icd",
        clock=lambda: next(times),
    )
    assert output["icd_matching"] == "sample-transcript-soap-icd"
    assert latency == {"transcription": 10, "soap_generation": 20, "icd_matching": 30, "overall": 64}


def test_cli_is_byte_reproducible_and_marks_simulation(tmp_path, capsys):
    output = tmp_path / "metrics.json"
    args = ["--dataset", "synthetic", "--json-output", str(output)]
    main(args)
    first = output.read_bytes()
    first_summary = capsys.readouterr().out
    main(args)
    assert output.read_bytes() == first
    assert capsys.readouterr().out == first_summary
    report = json.loads(first)
    assert report["prediction_origin"] == "simulated_fixture"
    assert report["model_versions"] is None
    assert report["aggregates"]["latency_ns"]["overall"]["mean"] is None
    assert len(report["examples"]) == 10
