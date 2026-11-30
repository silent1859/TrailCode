"""Compare the saved implementation immediately before the policy change."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys


def compare(baseline, output, *, include_pin_control=False):
    root, baseline, output = Path(__file__).resolve().parent, Path(baseline).resolve(), Path(output).resolve()
    if not (baseline / "s08_context_compact.py").is_file():
        raise ValueError("Compaction baseline source is missing")
    if output.exists() and any(output.iterdir()):
        raise ValueError("Output directory must be empty")
    output.mkdir(parents=True, exist_ok=True)
    results = {}
    for label, source in (("before", baseline), ("after", root)):
        process = subprocess.run([sys.executable, "-B", str(root / "evals" / "compaction_probe.py"), str(source),
                                  *(["--include-pin-control"] if include_pin_control else [])],
                                 cwd=source, env=dict(os.environ, PYTHONIOENCODING="utf-8"), capture_output=True,
                                 text=True, encoding="utf-8", timeout=30, check=True)
        results[label] = json.loads(process.stdout)
    report = {"offline": True, "include_pin_control": include_pin_control, "before_source": str(baseline), "after_source": str(root), "runs": results,
              "fixture_hashes": {str(path.relative_to(root)): sha256(path.read_bytes()).hexdigest() for path in (root / "context_eval.py", root / "evals" / "compaction_probe.py")},
              "notes": "相同构造历史，比较旧默认 50,000 字符预算与新默认 16,384 token 窗口。输入 token 为同一启发式估算器的结果，摘要使用预置响应，无真实 API 调用。"}
    (output / "comparison.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = ["# 压缩策略调整前后对照", "", report["notes"], "", "| 用例 | 估算输入 token 前→后 | 摘要请求前→后 | 原句文本可见前→后 | 原文回查前→后 |", "| --- | --- | --- | --- | --- |"]
    for before, after in zip(results["before"]["records"], results["after"]["records"]):
        lines.append(f"| {before['case']} | {before['estimated_input_tokens']} → {after['estimated_input_tokens']} | {before['summary_calls']} → {after['summary_calls']} | {before['constraint_preserved']} → {after['constraint_preserved']} | {before['original_evidence_readable']} → {after['original_evidence_readable']} |")
    lines += ["", "此次使用相同长历史，分别比较改动前后的默认策略。提前压缩降低了后续输入量，也增加摘要调用，并提前暴露模型摘要遗漏约束的风险。默认未预先固定测试答案；手动固定对照只有显式开启才运行，单列为 manual_pin_control。预置摘要只验证机制，不证明真实模型的质量、总 token 节约或费用下降。", ""]
    (output / "comparison.md").write_text("\n".join(lines), encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--include-pin-control", action="store_true", help="separate opt-in manual-pin component test")
    args = parser.parse_args()
    report = compare(args.baseline_root, args.output, include_pin_control=args.include_pin_control)
    print(json.dumps({label: result["records"] for label, result in report["runs"].items()}))


if __name__ == "__main__":
    main()
