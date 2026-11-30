"""Freeze a real Git baseline and compare offline runtime acceptance outcomes."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import zipfile


def compare(output, baseline="HEAD"):
    root = Path(__file__).resolve().parent
    output = Path(output).resolve()
    if output.exists() and any(output.iterdir()):
        raise ValueError("Output directory must be empty")
    output.mkdir(parents=True, exist_ok=True)
    commit = subprocess.check_output(["git", "rev-parse", "--verify", "--end-of-options", baseline + "^{commit}"], cwd=root, text=True).strip()
    archive = output / "baseline.zip"
    subprocess.run(["git", "archive", "--format=zip", "-o", str(archive), commit], cwd=root, check=True)
    snapshot = output / "baseline"
    snapshot.mkdir()
    with zipfile.ZipFile(archive) as zipped:
        for member in zipped.infolist():
            if not (snapshot / member.filename).resolve().is_relative_to(snapshot):
                raise ValueError("Unsafe archive member")
        zipped.extractall(snapshot)
    reports = {}
    for label, source in (("before", snapshot), ("after", root)):
        result = subprocess.run([sys.executable, "-B", str(root / "evals" / "runtime_probe.py"), str(source)],
                                cwd=source, env=dict(os.environ, PYTHONIOENCODING="utf-8"), capture_output=True,
                                text=True, encoding="utf-8", timeout=30, check=True)
        reports[label] = json.loads(result.stdout)
    metrics = []
    for before, after in zip(reports["before"]["records"], reports["after"]["records"]):
        if before["case"] != after["case"]:
            raise ValueError("Mismatched case IDs")
        metrics.append({"case": before["case"], "before": before["passed"], "after": after["passed"],
                        "delta": int(after["passed"]) - int(before["passed"])})
    report = {"baseline_commit": commit, "offline": True,
              "current_files": {file.name: sha256(file.read_bytes()).hexdigest() for file in sorted(root.glob("*.py"))},
              "fixture_sha256": sha256((root / "evals" / "runtime_probe.py").read_bytes()).hexdigest(),
              "runs": reports, "metrics": metrics,
              "limitations": "Five deterministic regression fixtures, not a production success rate or performance benchmark."}
    (output / "comparison.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    lines = ["# 离线改进前后对照", "", f"改进前固定为 Git 提交 `{commit}`，改进后为本次工作区代码。完整模块指纹、固定用例指纹和原始结果见同目录 `comparison.json`。", "",
             "使用同一脚本、同一环境、同一构造输入；未调用 LLM API。以下五项为定向回归用例，不能作为项目任务成功率。", "",
             "| 用例 | 改进前 | 改进后 |", "| --- | --- | --- |"]
    for row in metrics:
        lines.append(f"| {row['case']} | {'通过' if row['before'] else '未通过'} | {'通过' if row['after'] else '未通过'} |")
    lines += ["", "## 压缩对照", "", "| 固定摘要用例 | 改进前请求字符数 | 改进后请求字符数 | 改进前／后原句文本可见 |", "| --- | --- | --- | --- |"]
    for before, after in zip(reports["before"]["context"]["records"], reports["after"]["context"]["records"]):
        lines.append(f"| {before['case']} | {before.get('request_chars', '不支持')} | {after.get('request_chars', '不支持')} | {before.get('constraint_preserved', '不支持')} / {after.get('constraint_preserved', '不支持')} |")
    lines += ["", "遗漏约束的摘要是故意构造的反例，评测应判为失败。固定约束用例在旧版不支持，标为功能新增，不计算百分比提升。耗时只是单次诊断观测，不作为性能提升结论。", ""]
    (output / "comparison.md").write_text("\n".join(lines), encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", default="HEAD")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = compare(args.output, args.baseline)
    print(json.dumps({"baseline_commit": report["baseline_commit"], "metrics": report["metrics"]}))


if __name__ == "__main__":
    main()
