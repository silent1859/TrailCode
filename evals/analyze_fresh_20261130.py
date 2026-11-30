"""Offline metrics from the frozen fresh campaign. Does not call any API."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
from statistics import median


def usage(rows):
    known = [row['usage'] for row in rows if row.get('usage')]
    return {
        'actual_requests': sum(bool(row.get('attempted')) for row in rows),
        'input_tokens': sum(row.get('prompt_tokens', 0) for row in known),
        'output_tokens': sum(row.get('completion_tokens', 0) for row in known),
        'total_tokens': sum(row.get('total_tokens', 0) for row in known),
        'missing_usage_requests': sum(bool(row.get('attempted')) and not row.get('usage') for row in rows),
        'median_request_ms': median([row['duration_ms'] for row in rows if row.get('duration_ms') is not None]) if rows else None,
    }


def record_batches(rows):
    batches = []
    for row in rows:
        messages = row['request'].get('messages', [])
        if not messages or 'records:\n' not in str(messages[-1].get('content', '')):
            continue
        records = [json.loads(line) for line in messages[-1]['content'].split('records:\n', 1)[1].splitlines() if line.startswith('{')]
        if not all('char_start' in record for record in records):
            continue
        batches.append(records)
    return batches


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--campaign', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    data = json.loads((args.campaign / 'campaign.json').read_text(encoding='utf-8'))
    summary = json.loads((args.campaign / 'summary.json').read_text(encoding='utf-8'))
    gold = json.loads((args.campaign / 'private-gold.json').read_text(encoding='utf-8'))
    cases, requests = data['cases'], data['requests']
    args.output.mkdir(parents=True, exist_ok=True)
    report = {'scope': 'Offline deterministic metrics; semantic review is separate and manual.',
              'cases': len(cases), 'status_counts': dict(Counter(row['status'] for row in cases)),
              'api_requests': summary['actual_api_requests'], 'usage': summary['usage'],
              'provider_failed_requests': [row['case'] for row in requests if row['attempted'] and row['status'] == 'failed'],
              'source_unchanged': summary['source_unchanged'], 'comparisons': summary['comparisons']}
    assert summary['actual_api_requests'] == sum(row['attempted'] for row in requests) + 1 == 100
    assert not report['provider_failed_requests']
    assert sum(row.get('usage', {}).get('total_tokens', 0) for row in requests) + json.loads((args.campaign / 'preflight.json').read_text(encoding='utf-8'))['usage']['total_tokens'] == summary['usage']['total_tokens']
    report['phases'] = {phase: usage([row for row in requests if row['case'].startswith(phase + '/')])
                        for phase in ('multiturn', 'stress', 'giant', 'workflow', 'memory', 'retrieval', 'tools', 'service', 'recovery')}
    exact = [row for row in cases if row.get('quality') is not None]
    report['exact_config'] = {'checked_answers': len(exact), 'passed': sum(row['quality']['passed'] is True for row in exact),
                              'scope': 'Only typed configuration fields; not prose or summary factual accuracy.'}
    report['same_multiturn_fixtures'] = all(len({row['fixture_sha256'] for row in cases if row['case'].startswith('multiturn/' + scenario + '/') and row['case'].endswith('/' + str(number).zfill(2))}) == 1
                                             for scenario, count in (('short', 4), ('long', 12)) for number in range(1, count + 1))
    stress = {arm: usage([row for row in requests if row['case'].startswith('stress/' + arm + '/')]) for arm in ('raw', 'current')}
    stress['current_first_round'] = usage([row for row in requests if row['case'] == 'stress/current/00'])
    stress['raw_first_round'] = usage([row for row in requests if row['case'] == 'stress/raw/00'])
    stress['three_round_reduction_pct'] = 100 * (1 - stress['current']['total_tokens'] / stress['raw']['total_tokens'])
    stress['first_round_change_pct'] = 100 * (stress['current_first_round']['total_tokens'] / stress['raw_first_round']['total_tokens'] - 1)
    report['stress'] = stress
    report['summary_input_coverage'] = {}
    for prefix in ('stress/current/', 'giant/'):
        batches = record_batches([row for row in requests if row['case'].startswith(prefix)])
        spans = defaultdict(list)
        for number, batch in enumerate(batches):
            for record in batch:
                spans[record['ref_id']].append({'batch': number + 1, 'seq': record['seq'],
                    **{key: record[key] for key in ('char_start', 'char_end', 'total_chars', 'fragment')}})
        complete = True
        for ranges in spans.values():
            cursor = 0
            for span in ranges:
                complete &= span['char_start'] == cursor
                cursor = span['char_end']
            complete &= cursor == ranges[-1]['total_chars']
        report['summary_input_coverage'][prefix] = {'batches': len(batches), 'unique_records': len(spans),
            'all_records_continuous_and_complete': bool(complete), 'fragmented_records': [ranges for ranges in spans.values() if len(ranges) > 1]}
    retrieval = [row for row in cases if row['case'].startswith('retrieval/')]
    relevant = [row for row in retrieval if row['recall_at_5'] is not None]
    candidates = {}
    for key in ('bm25_ids', 'dense_ids', 'fused_ids'):
        values = []
        for row in relevant:
            expected = set(gold['retrieval'][row['case'].split('/')[-1]])
            stage = next(item for item in row['diagnostics'] if item.get('stage') == 'candidate_retrieval')
            values.append(len(set(stage[key]) & expected) / len(expected))
        candidates[key] = sum(values) / len(values)
    report['retrieval'] = {'cases': len(retrieval), 'valid_model_selections': sum(row['valid_model_selection'] for row in retrieval),
        'exact_selection_passes': sum(row['passed'] is True for row in retrieval),
        'mean_recall_at_5': sum(row['recall_at_5'] for row in relevant) / len(relevant),
        'candidate_mean_recall': candidates, 'irrelevant_injected': sum(row['irrelevant_injected'] for row in retrieval),
        'rows': [{key: row[key] for key in ('case', 'candidate_recall', 'recall_at_5', 'irrelevant_injected', 'valid_model_selection', 'passed')} for row in retrieval]}
    reviews = [row for row in cases if row['case'].startswith('workflow/')]
    report['reviews'] = []
    for row in reviews:
        result = row.get('details', {}).get('result', {})
        original_ids = [trigger['trigger_id'] for candidate in result.get('candidates', []) for trigger in candidate['triggers']]
        final_ids = [trigger['trigger_id'] for group in result.get('groups', []) for trigger in group['triggers']]
        report['reviews'].append({'case': row['case'], 'api_requests': row['api_requests'],
            'usage': usage([request for request in requests if request['case'] == row['case']]),
            'counts': result.get('counts'), 'review_status': result.get('review_status'),
            'trigger_id_coverage_exactly_once': sorted(original_ids) == sorted(final_ids) and len(final_ids) == len(set(final_ids)) if original_ids else None,
            'findings': row['findings'], 'scope': 'Root semantics manually checked in semantic-review.json; trigger ID coverage does not validate truth.'})
    (args.output / 'analysis.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    # Compact model evidence retains all semantic outputs, but leaves large histories/requests local.
    excluded = {'events', 'context_usage', 'history', 'new_messages', 'shown_catalog', 'diagnostics'}
    compact = [{key: value for key, value in row.items() if key not in excluded} for row in cases]
    (args.output / 'case-results.json').write_text(json.dumps(compact, ensure_ascii=False, indent=2), encoding='utf-8')
    for name in ('summary.json', 'plan.json', 'workflow-behavior.json', 'bge-runtime.json'):
        (args.output / name).write_bytes((args.campaign / name).read_bytes())
    for source, target in (('fresh-suite-offline-20261130.log', 'offline.log'), ('fresh-suite-web-20261130.log', 'web.log'),
                           ('fresh-suite-preflight-tests-20261130.log', 'targeted.log')):
        (args.output / target).write_bytes((root / '.codeagent' / source).read_bytes())
    recovery = cases[-1]
    assert recovery['case'] == 'recovery/prompted-archived-count'
    (args.output / 'recovery-evidence.json').write_text(json.dumps(recovery, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'stress': stress, 'coverage': report['summary_input_coverage'], 'retrieval': report['retrieval'],
                      'phases': report['phases'], 'exact_config': report['exact_config']}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
