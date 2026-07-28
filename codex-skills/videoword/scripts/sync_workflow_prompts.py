"""Extract model-node prompts from the two Coze workflow exports."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

import yaml


MAIN_ORDER = [
    ("188438", "关键词提取"),
    ("162712", "前叙总结"),
    ("1701365", "前叙总结_1"),
    ("1948342", "后叙总结"),
    ("189401", "叙事内容生成"),
    ("108918", "叙事内容扩写"),
    ("1309830", "可汗内容生成"),
    ("1060072", "可汗内容扩写"),
    ("163113", "具体梗选择"),
]
SUB_ORDER = [("188006", "改写大模型")]


def find_node(document: dict, node_id: str) -> dict:
    for node in document.get("nodes", []):
        if node.get("id") == node_id:
            return node
        for nested in node.get("nodes", []):
            if nested.get("id") == node_id:
                return nested
    raise KeyError(f"Node {node_id} not found")


def value_by_name(node: dict, name: str, default: str = "") -> str:
    for item in node.get("parameters", {}).get("llmParam", []):
        if item.get("name") == name:
            value = item.get("input", {}).get("value", default)
            return "" if value is None else str(value)
    return default


def safe_filename(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", name)


def render_prompt(sequence: int, node: dict, filename_title: str) -> str:
    params = node.get("parameters", {})
    inputs = []
    for item in params.get("node_inputs", []):
        inputs.append(item.get("name", ""))
    system_prompt = value_by_name(node, "systemPrompt").strip()
    model_name = value_by_name(node, "modelName")
    return (
        f"# {sequence}_{filename_title}\n\n"
        f"- 节点 ID：`{node.get('id')}`\n"
        f"- 节点类型：`{node.get('type')}`\n"
        f"- 导出时模型：`{model_name}`\n"
        f"- 节点输入变量：{', '.join(f'`{x}`' for x in inputs) or '无'}\n"
        f"- 说明：本文件由工作流导出 YAML 自动生成；运行时使用当前 Codex 对话模型，不使用上面的导出模型。\n\n"
        "## System Prompt\n\n"
        f"{system_prompt}\n"
    )


def generate(yaml_path: Path, order: list[tuple[str, str]], output_dir: Path, offset: int = 0) -> int:
    document = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    output_dir.mkdir(parents=True, exist_ok=True)
    generated = 0
    for index, (node_id, title) in enumerate(order, start=1 + offset):
        node = find_node(document, node_id)
        target = output_dir / f"{index}_{safe_filename(title)}.md"
        target.write_text(render_prompt(index, node, title), encoding="utf-8")
        generated += 1
    return generated


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--main-yaml", type=Path, required=True)
    parser.add_argument("--sub-yaml", type=Path, required=True)
    parser.add_argument("--project-dir", type=Path, required=True)
    args = parser.parse_args()
    out = args.project_dir / "propmt"
    main_count = generate(args.main_yaml, MAIN_ORDER, out)
    sub_count = generate(args.sub_yaml, SUB_ORDER, out, offset=len(MAIN_ORDER))
    print(f"generated={main_count + sub_count} output={out}")


if __name__ == "__main__":
    main()
