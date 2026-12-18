#!/usr/bin/env bash
# Missing usage and repeated lifecycle events must not masquerade as measured spend.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
python3 - "$ROOT/core/infra/telemetry-digest.sh" <<'PY'
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

SCRIPT = sys.argv.pop()

class Coverage(unittest.TestCase):
    def digest(self, records, human=False):
        with tempfile.TemporaryDirectory() as folder:
            log = pathlib.Path(folder) / 'routing.jsonl'
            log.write_text(''.join(json.dumps({'gate': 'model-routing-observer',
                'origin': 'session', **record}) + '\n' for record in records))
            command = ['bash', SCRIPT, '--model', '--routing-log', str(log)]
            if not human:
                command.append('--json')
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout if human else json.loads(result.stdout)

    def test_measured_zero_estimate_and_missing_are_distinct(self):
        result = self.digest([{'total_tokens': 0}, {'prompt_chars': 400}, {}])
        self.assertEqual(result['usage_coverage'], {'measured': 1, 'estimated': 1, 'missing': 1})
        self.assertEqual(result['routing_events'], 3)
        self.assertEqual(result['records'], 3)

    def test_missing_usage_is_not_zero_spend(self):
        result = self.digest([{}])
        self.assertIsNone(result['total_rel_cost'])
        self.assertEqual(result['tier_spend'], [])
        self.assertEqual(result['usage_coverage']['missing'], 1)

    def test_invalid_usage_never_enters_aggregate(self):
        result = self.digest([{'total_tokens': value} for value in
            [-1, float('nan'), float('inf'), True, '100', 10 ** 400]] + [{'total_tokens': 0}])
        self.assertEqual(result['skipped_malformed'], 6)
        self.assertEqual(result['usage_coverage']['measured'], 1)
        self.assertEqual(result['total_rel_cost'], 0)

    def test_lifecycle_duplicates_count_once_per_session_agent(self):
        records = [dict(event=event, source='subagent_event', session_id=session,
            agent_id='agent-a') for session in ['s1', 's2']
            for event in ['SubagentStart', 'SubagentStop', 'SubagentStart']]
        records += [dict(event='SubagentStop', source='subagent_event', agent_id='')]
        records += [dict(source='post_tool_use', total_tokens=100)]
        result = self.digest(records)
        self.assertEqual(result['routing_events'], 8)
        self.assertEqual(result['records'], 1)
        self.assertEqual(result['dispatch_counts']['identified_lifecycle'], 2)
        self.assertEqual(result['dispatch_counts']['unidentified_lifecycle_rows'], 1)
        self.assertFalse(result['dispatch_counts']['joinable'])
        self.assertIn('not additive', result['dispatch_counts']['caveat'])
        self.assertEqual(result['usage_coverage'], {'measured': 1, 'estimated': 0, 'missing': 0})

    def test_human_report_labels_estimates_and_count_limits(self):
        report = self.digest([{'prompt_chars': 400}, {}], human=True)
        self.assertIn('measured=0 estimated=1 missing=1', report)
        self.assertIn('not currency', report)
        self.assertIn('not additive', report)

unittest.main()
PY
