"""Score authored synthetic outputs without loading models or application services."""
import argparse
import hashlib
import json
from pathlib import Path
from statistics import mean
import sys

from evaluation.metrics import LATENCY_STAGES, attribution, coverage, icd_ranking, ratio, word_errors

DATASET = Path(__file__).with_name("synthetic.json")
METRIC_VERSION = "acs-offline-metrics-v1"


def evaluate_example(case, k, *, latency_ns=None):
    reference = case.get("reference_transcript")
    transcript = case.get("simulated_transcript")
    statements = case.get("statements")
    source_segments = case.get("source_segments")
    facts = evidence = None
    if statements is not None:
        facts = coverage(case.get("expected_facts", {}), [s["id"] for s in statements],
                         case.get("statement_labels"))
        if source_segments is not None:
            evidence = attribution(
                (case["id"], case["transcript_revision"]), source_segments.keys(),
                [s["references"] for s in statements],
            )
            evidence["unsupported_statement_rate"] = facts["unsupported_statement_rate"] if facts else None
            evidence["segments_without_timestamps"] = sum(
                segment["start_ms"] is None or segment["end_ms"] is None
                for segment in source_segments.values()
            )
    ranked, codes = case.get("simulated_icd_codes"), case.get("reference_icd_codes")
    return dict(
        id=case["id"],
        transcription=word_errors(reference, transcript) if reference is not None and transcript is not None else None,
        soap_facts=facts,
        evidence=evidence,
        icd=icd_ranking(ranked, codes, k) if ranked is not None and codes is not None else None,
        latency_ns={stage: (latency_ns or {}).get(stage) for stage in LATENCY_STAGES},
    )


def aggregate(results):
    def records(key):
        return [result[key] for result in results if result[key] is not None]

    def totals(rows, keys):
        return {key: sum(row[key] for row in rows) for key in keys}

    transcription = records("transcription")
    nonempty = [row for row in transcription if row["reference_words"]]
    wer = totals(nonempty, ("errors", "reference_words"))
    wer.update(wer=ratio(wer["errors"], wer["reference_words"]), scored_examples=len(nonempty),
               empty_reference_examples=len(transcription) - len(nonempty))
    facts = records("soap_facts")
    coverage_counts = totals(facts, ("supported_expected_facts", "missing_expected_facts",
                                    "unsupported_statements", "labeled_statements", "unlabeled_statements"))
    coverage_counts["unsupported_statement_rate"] = ratio(
        coverage_counts["unsupported_statements"], coverage_counts["labeled_statements"])
    evidence = records("evidence")
    references = totals(evidence, ("valid_references", "submitted_references", "unknown_segment_references",
                                   "incorrect_consultation_references", "incorrect_revision_references",
                                   "statements_without_references", "segments_without_timestamps"))
    references["valid_reference_rate"] = ratio(references["valid_references"], references["submitted_references"])
    icd = records("icd")
    ranked = [row for row in icd if row["relevant_available"]]
    no_code = [row["abstained_when_no_code"] for row in icd if row["abstained_when_no_code"] is not None]
    return dict(
        transcription=wer if transcription else None,
        soap_facts=coverage_counts | {"scored_examples": len(facts)} if facts else None,
        evidence=references | {"scored_examples": len(evidence)} if evidence else None,
        icd=dict(scored_examples=len(icd), ranking_examples=len(ranked),
                 relevant_retrieved=sum(row["relevant_retrieved"] for row in ranked),
                 macro_precision_at_k=mean(row["precision_at_k"] for row in ranked) if ranked else None,
                 macro_recall_at_k=mean(row["recall_at_k"] for row in ranked) if ranked else None,
                 no_code_examples=len(no_code), correct_abstentions=sum(no_code)) if icd else None,
        latency_ns={stage: latency_summary(results, stage) for stage in LATENCY_STAGES},
    )


def latency_summary(results, stage):
    samples = [row["latency_ns"][stage] for row in results if row["latency_ns"][stage] is not None]
    return {"measured_examples": len(samples), "mean": mean(samples) if samples else None}


def evaluate(k):
    raw = DATASET.read_bytes()
    dataset = json.loads(raw)
    results = [evaluate_example(case, k) for case in dataset["examples"]]
    return dict(
        dataset=dataset["id"], dataset_sha256=hashlib.sha256(raw).hexdigest(),
        configuration={"version": METRIC_VERSION, "icd_k": k},
        prediction_origin="simulated_fixture", label_origin="authored_synthetic",
        model_versions=None, prompt_version=None,
        examples=results, aggregates=aggregate(results),
    )


def summary(report):
    metrics = report["aggregates"]
    wer, facts, evidence, icd = (metrics[key] for key in ("transcription", "soap_facts", "evidence", "icd"))
    k = report["configuration"]["icd_k"]
    return (
        f"{report['dataset']} · {len(report['examples'])} examples · authored simulated outputs\n"
        f"WER {wer['errors']}/{wer['reference_words']} = {wer['wer']:.2%}\n"
        f"SOAP facts: {facts['supported_expected_facts']} covered, {facts['missing_expected_facts']} missing, "
        f"{facts['unsupported_statements']} unsupported statements (supplied labels)\n"
        f"Evidence: {evidence['valid_references']}/{evidence['submitted_references']} structurally valid references, "
        f"{evidence['statements_without_references']} statements without references\n"
        f"ICD precision@{k} {icd['macro_precision_at_k']:.3f}, recall@{k} {icd['macro_recall_at_k']:.3f}, "
        f"correct abstentions {icd['correct_abstentions']}/{icd['no_code_examples']}\n"
        "Real-model latency, model/prompt versions, and clinical accuracy: unavailable"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", choices=["synthetic"], default="synthetic")
    parser.add_argument("--k", type=int, default=3)
    parser.add_argument("--json-output", type=Path, help="Write JSON to a file instead of stdout")
    args = parser.parse_args(argv)
    if args.k < 1:
        parser.error("--k must be a positive integer")
    report = evaluate(args.k)
    encoded = json.dumps(report, indent=2, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n"
    if args.json_output:
        args.json_output.write_text(encoded, encoding="utf-8")
        print(summary(report))
    else:
        sys.stdout.write(encoded)
        print(summary(report), file=sys.stderr)


if __name__ == "__main__":
    main()
