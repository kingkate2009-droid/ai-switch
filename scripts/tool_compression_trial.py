"""Compare synthetic fixtures, or preview one local UTF-8 result without a gateway call."""
import argparse
import json
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.tool_compression import MAX_FIELD, compact_text


def read_lines(text):
    for line in text.split('\n'):
        if line.startswith('[AI Switch directory] '):
            prefix, names = json.loads(line.removeprefix('[AI Switch directory] '))
            yield from (prefix + n for n in names)
        elif line.startswith('[AI Switch repeat x'):
            num, value = line.removeprefix('[AI Switch repeat x').split('] ', 1)
            for _ in range(int(num)):
                yield value
        else:
            yield line


def trial():
    prefix = 'workspace/fixtures/components/long_directory/'
    paths = [prefix + f'part_{i}.json' for i in range(64)]
    status = 'INFO waiting for local fixture'
    error = 'ERROR step=build code=17 description=missing manifest'
    fixtures = [('\n'.join(paths), lambda lines: (len(lines), lines[32], lines[-1]), (64, paths[32], paths[-1])),
                ('\n'.join([status]*80 + [error]*3 + ['DONE']), lambda lines: ([s for s in lines if 'ERROR' in s], lines[-1]), ([error]*3, 'DONE')),
                ('完成\n\nnext step\n', lambda lines: lines, ['完成', '', 'next step', ''])]
    report = {}
    for key, (text, task, answer) in zip(('directory', 'build_log', 'short_text'), fixtures):
        timings = []
        for _ in range(100):
            started = time.perf_counter_ns()
            compact = compact_text(text)
            timings.append((time.perf_counter_ns() - started) / 1000)
        original = text.split('\n'); decoded = list(read_lines(compact))
        report[key] = dict(before_chars=len(text), after_chars=len(compact),
                           raw_correct=task(original) == answer, compressed_correct=task(decoded) == answer,
                           exact_roundtrip=original == decoded, median_transform_us=round(statistics.median(timings), 2))
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--preview', type=Path, help='Print the supplied local text and its transformed version')
    args = parser.parse_args()
    if args.preview:
        with args.preview.open(encoding='utf-8', newline='') as file:
            text = file.read(MAX_FIELD + 1)
        if len(text) > MAX_FIELD:
            parser.error('Field exceeds compression limit')
        print(json.dumps(dict(original=text, forwarded=compact_text(text)), ensure_ascii=False, indent=2))
    else:
        report = trial()
        print(json.dumps(report, indent=2))
        sys.exit(0 if all(r['raw_correct'] and r['compressed_correct'] and r['exact_roundtrip'] for r in report.values()) else 1)
