"""Publish a manual or automated execution report without rerunning tests."""
import argparse
import json
from pathlib import Path

from config import get_settings
from tools.tms_execution import TmsExecutionPublisher, validate_results
from utils.artifacts import write_text_atomic


def main():
    parser = argparse.ArgumentParser(description='回写已执行用例到用例平台，测试冒烟通过须截图')
    parser.add_argument('--story', type=int, required=True)
    parser.add_argument('--results', required=True)
    parser.add_argument('--evidence-root', required=True)
    parser.add_argument('--receipt', required=True)
    parser.add_argument('--write', action='store_true')
    args = parser.parse_args()
    rows = json.loads(Path(args.results).read_text(encoding='utf-8'))['cases']
    validated = validate_results(rows, args.evidence_root)
    if not args.write:
        print(json.dumps({'mode': 'preview', 'passed_case_ids': [r['id'] for r, _ in validated],
                          'note': '真实写入时进一步校验计划归属和测试冒烟截图'}, ensure_ascii=False))
        return
    receipt = TmsExecutionPublisher(get_settings()).publish(args.story, rows, args.evidence_root)
    write_text_atomic(args.receipt, json.dumps(receipt, ensure_ascii=False, indent=2))
    print(json.dumps(receipt, ensure_ascii=False))


if __name__ == '__main__':
    main()
