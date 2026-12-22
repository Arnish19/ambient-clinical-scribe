"""Deterministic metrics over explicit references, rankings and annotations."""
import re
from time import perf_counter_ns
import unicodedata

LATENCY_STAGES = ("transcription", "soap_generation", "icd_matching", "overall")


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def words(text):
    normalized = unicodedata.normalize("NFKC", text).casefold().replace("’", "'")
    return re.findall(r"[^\W_]+(?:'[^\W_]+)*", normalized)


def word_errors(reference, hypothesis):
    ref, hyp = words(reference), words(hypothesis)
    # Each cell carries (substitutions, deletions, insertions). Ties
    # choose diagonal, deletion, then insertion in that order.
    previous = [(0, 0, j) for j in range(len(hyp) + 1)]
    for i, ref_word in enumerate(ref, 1):
        current = [(0, i, 0)]
        for j, hyp_word in enumerate(hyp, 1):
            s, d, ins = previous[j - 1]
            diagonal = (s + (ref_word != hyp_word), d, ins)
            s, d, ins = previous[j]
            deletion = (s, d + 1, ins)
            s, d, ins = current[-1]
            insertion = (s, d, ins + 1)
            current.append(min((diagonal, deletion, insertion), key=sum))
        previous = current
    substitutions, deletions, insertions = previous[-1]
    errors = substitutions + deletions + insertions
    return dict(substitutions=substitutions, deletions=deletions, insertions=insertions,
                reference_words=len(ref), errors=errors,
                wer=ratio(errors, len(ref)) if ref or hyp else 0.0)


def coverage(expected, statement_ids, labels):
    if labels is None:
        return None
    ids = set(statement_ids)
    if len(ids) != len(statement_ids) or set(labels) - ids:
        raise ValueError("Coverage labels must address distinct generated statements.")
    supported_facts = set()
    unsupported = 0
    for label in labels.values():
        facts = set(label["facts"])
        supported = label["supported"]
        if type(supported) is not bool or facts - expected.keys() or (facts and not supported):
            raise ValueError("Invalid supplied statement label.")
        if supported:
            supported_facts.update(facts)
        else:
            unsupported += 1
    return dict(supported_expected_facts=len(supported_facts),
                missing_expected_facts=len(expected) - len(supported_facts),
                unsupported_statements=unsupported, labeled_statements=len(labels),
                unlabeled_statements=len(ids - labels.keys()),
                unsupported_statement_rate=ratio(unsupported, len(labels)))


def attribution(scope, segment_ids, statement_references):
    counts = dict(valid_references=0, unknown_segment_references=0,
                  incorrect_consultation_references=0, incorrect_revision_references=0)
    missing = 0
    for references in statement_references:
        missing += not references
        for consultation, revision, segment in references:
            if consultation != scope[0]:
                counts["incorrect_consultation_references"] += 1
            elif revision != scope[1]:
                counts["incorrect_revision_references"] += 1
            elif segment not in segment_ids:
                counts["unknown_segment_references"] += 1
            else:
                counts["valid_references"] += 1
    total = sum(counts.values())
    return counts | dict(submitted_references=total, statements_without_references=missing,
                         valid_reference_rate=ratio(counts["valid_references"], total))


def icd_ranking(ranked, reference, k):
    if type(k) is not int or k < 1:
        raise ValueError("K must be a positive integer.")
    relevant = set(reference)
    retrieved = len(set(ranked[:k]) & relevant)
    return dict(relevant_retrieved=retrieved, relevant_available=len(relevant),
                precision_at_k=retrieved / k if relevant else None,
                recall_at_k=ratio(retrieved, len(relevant)),
                abstained_when_no_code=None if relevant else not ranked)


def measure_pipeline(audio, *, transcribe, generate_soap, match_icd, clock=perf_counter_ns):
    """Measure an explicitly supplied eager pipeline, with a monotonic clock."""
    started = clock()
    outputs, latency_ns = {}, {}
    value = audio
    for stage, operation in zip(LATENCY_STAGES[:-1], (transcribe, generate_soap, match_icd), strict=True):
        stage_start = clock()
        value = operation(value)
        latency_ns[stage] = clock() - stage_start
        outputs[stage] = value
    latency_ns["overall"] = clock() - started
    return outputs, latency_ns
