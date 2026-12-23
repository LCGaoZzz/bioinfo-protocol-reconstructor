"""Render traceability.tsv from a schema-checked reconstruction manifest."""

from __future__ import annotations

import csv
import io

from validate_reconstruction import TRACE_HEADER


def _locator(item: dict) -> str:
    return f"{item['evidence_id']}@{item['source_id']}/{item['locator']}"


def _evidence(items: list[dict]) -> str:
    return ", ".join(
        f"{_locator(item)} ({item['evidence_class']})" for item in items
    ) or "未找到证据"


def _parameter(item: dict) -> str:
    status = item["value_status"]
    # The validator checks str(value) verbatim, including Boolean and structured values.
    value = item["value"]
    if status == "unreported":
        value = "未报告"
    elif isinstance(value, str):
        value = f'"{value}"'
    elif value is None:
        value = "null"
    details = [status, ", ".join(item["evidence_refs"])]
    if item.get("execution_record_refs"):
        details.append("运行 " + ", ".join(item["execution_record_refs"]))
    if item.get("implementation_literal"):
        details.append("代码 " + item["implementation_literal"])
    if item.get("inference_rationale"):
        details.append("推断依据 " + item["inference_rationale"])
    unit = f" {item['unit']}" if item.get("unit") else ""
    return f"{item['name']}={value}{unit} ({' | '.join(details)})"


def _code(item: dict) -> str:
    return (
        f"代码 {item['evidence_id']}@{item['source_id']} "
        f"{item['path'] or '未提供'}:{item['locator'] or '未定位'} "
        f"({item['scope']}, {item['evidence_status']}, snapshot={item['snapshot'] or 'missing'})"
    )


def _artifacts(items: list[dict]) -> str:
    return ", ".join(
        f"{item['artifact_id']} {item['path']} ({item['semantic_type']}, "
        f"fingerprint={item['fingerprint'] or 'missing'})"
        for item in items
    ) or "未提供"


def _issue(item: dict, locators: dict[str, str]) -> str:
    def refs(key: str) -> str:
        return ", ".join(locators.get(ref, ref) for ref in item[key])

    state = "阻塞" if item["blocking"] else "未解决"
    if item["resolved"]:
        state = "已解决"
    text = (
        f"{item['kind']} {item['issue_id']} ({item['topic']}, {state}) "
        f"{item['description']} [证据 {refs('evidence_refs')}] 影响 {item['impact']}"
    )
    if item["resolved"]:
        text += f" 解决方式 {item['resolution']} [证据 {refs('resolution_evidence_refs')}]"
    return text


def _row(analysis: dict) -> list[str]:
    claim = analysis["paper_claim"]
    figure = analysis["figure_panel"]
    method = analysis["method_parameters"]
    code = analysis["code_locations"]
    artifacts = analysis["inputs_outputs"]
    locators = {
        item["evidence_id"]: _locator(item)
        for items in (claim["evidence"], figure["evidence"], method["evidence"], code)
        for item in items
        if item["locator"]
    }
    issues = "; ".join(_issue(item, locators) for item in analysis["conflicts_gaps"])
    if not issues:
        issues = (
            "未登记冲突或缺口"
            if analysis["reproduction_status"] in {"受阻", "材料冲突"}
            else "无已知冲突或阻塞缺口"
        )
    method_parts = [f"方法 {method['summary']}", _evidence(method["evidence"])]
    method_parts.extend(_parameter(item) for item in method["parameters"])
    io_parts = [
        "输入 " + _artifacts(artifacts["inputs"]),
        "输出 " + _artifacts(artifacts["outputs"]),
    ]
    if analysis["execution_record_ids"]:
        io_parts.append("运行记录 " + ", ".join(analysis["execution_record_ids"]))
    return [
        analysis["analysis_id"],
        f"正文 {claim['summary']}; {_evidence(claim['evidence'])}",
        f"图版 {', '.join(figure['ids']) or '未找到'} ({figure['source_mode']}); "
        f"{figure['display_summary']}; {_evidence(figure['evidence'])}",
        "; ".join(method_parts),
        "; ".join(_code(item) for item in code) or "未提供/未找到代码",
        "; ".join(io_parts),
        analysis["reproduction_status"],
        issues,
    ]


def render_traceability(manifest: dict) -> str:
    """Keep manifest order and declared statuses. Validation determines their validity."""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter="\t", lineterminator="\n")
    writer.writerow(TRACE_HEADER)
    field_limit = csv.field_size_limit()
    for analysis in manifest["analyses"]:
        cells = _row(analysis)
        for column, cell in zip(TRACE_HEADER, cells):
            # Replacing tabs or line breaks would silently change exact evidence tokens.
            if any(char in cell for char in "\t\r\n"):
                raise ValueError(
                    f"{analysis['analysis_id']} / {column}: traceability.tsv requires "
                    "single-line manifest values without tabs"
                )
            if len(cell) > field_limit:
                raise ValueError(
                    f"{analysis['analysis_id']} / {column}: traceability.tsv exceeds "
                    f"the CSV reader limit of {field_limit} characters per cell"
                )
        writer.writerow(cells)
    return buffer.getvalue()
