"""离线检查目录内的真实JMX，仅输出聚合数字，不发送业务请求或写平台数据。"""

import argparse
import json
from collections import Counter
from pathlib import Path

from lxml import etree
from pydantic import ValidationError

from applications.mcp.services.drafts.rules import step_entries
from applications.mcp.errors import ToolError
from applications.mcp.services.imports.jmx_to_draft import convert_jmeter
from applications.mcp.services.imports.merge import source_record
from applications.mcp.services.imports.result import Conversion
from applications.mcp.schemas.import_schema import MAX_FILE
from applications.mcp.services.jmeter.extractors.regex import regex_rule
from applications.mcp.services.jmeter.scripting.script import translate
from core.exceptions import ParameterException


def inventory(tree: etree._Element, counts: Counter) -> None:
    """单独统计启用组件，不把作用域展开次数计为源码数量。

    :param tree: 当前组件树
    :param counts: 分类统计
    :return: 无
    """
    for node, children in zip(tree[::2], tree[1::2]):
        if node.get("enabled", "true").lower() == "false":
            continue
        kind = node.tag
        if kind in {"JDBCSampler", "JDBCPreProcessor", "JDBCPostProcessor"}:
            counts[kind] += 1
        if kind in {"JSR223Sampler", "JSR223PreProcessor", "JSR223PostProcessor", "JSR223Assertion",
                    "BeanShellSampler", "BeanShellPreProcessor", "BeanShellPostProcessor",
                    "BeanShellAssertion", "RegexExtractor"}:
            if kind == "RegexExtractor":
                try:
                    mapped = bool(regex_rule(node))
                except ValueError:
                    mapped = False
            else:
                mapped = translate(node, "sample", "n1") is not None
            counts[kind + (".mapped" if mapped else ".review")] += 1
        inventory(children, counts)


def verify(directory: Path) -> dict:
    """检查启用组件的规则覆盖率及整文件草稿兼容性。

    :param directory: 存放JMX的目录
    :return: 文件处理结果、组件覆盖、生成步骤和阻断原因统计
    """
    files, components, steps, blockers = Counter(), Counter(), Counter(), Counter()
    for path in directory.rglob("*.jmx"):
        files["total"] += 1
        data = path.read_bytes()
        parser = etree.XMLParser(resolve_entities=False, no_network=True, remove_comments=True, remove_pis=True)
        try:
            root = etree.fromstring(data, parser)
        except etree.XMLSyntaxError:
            files["invalid_xml"] += 1
            continue
        if root.getroottree().docinfo.doctype or root.tag != "jmeterTestPlan" or len(root) != 1:
            files["invalid_plan"] += 1
            continue
        inventory(root[0], components)
        has_scripts = any(isinstance(n.tag, str) and n.tag.startswith("JSR223") for n in root.iter())
        if has_scripts:
            files["with_jsr223"] += 1
            if len(data) > MAX_FILE:
                files["jsr223_over_upload_limit"] += 1
        conversion = Conversion("sample", "012345678912_")
        try:
            convert_jmeter(data, 1, {}, conversion, enabled_only=True)
            source_record(conversion, "sample", "offline", "jmeter")
        except ToolError as error:
            files[error.code] += 1
            continue
        except ParameterException:
            files["native_preview_rejected"] += 1
            continue
        except ValidationError:
            files["draft_schema_rejected"] += 1
            continue
        if not conversion.scripts:
            files["no_steps"] += 1
            continue
        files["draft_structure_valid"] += 1
        # 仅统计导入本身。实际执行还需具备项目权限、运行环境和业务数据。
        complete = (not any(issue["severity"] == "blocking" for issue in conversion.issues)
                    and all(not step.get("skipped") for _, step, _ in step_entries(conversion.scripts)))
        files["all_enabled_without_blockers"] += int(complete)
        if has_scripts:
            files["jsr223_draft_structure_valid"] += 1
            files["jsr223_all_enabled_without_blockers"] += int(complete)
            for _, step, _ in step_entries(conversion.scripts):
                steps[step["kind"] + (".skipped" if step.get("skipped") else ".enabled")] += 1
            if len(data) <= MAX_FILE:
                files["jsr223_uploadable_without_blockers"] += int(complete)
            steps["json_rows"] += sum(i["code"] == "JMX_JSON_ROWS" for i in conversion.items)
            steps["setup_sources"] += sum("columns" in i for i in conversion.items if i["code"] == "JMX_JDBC_REQUIRED")
            steps["regex"] += sum(i["code"] == "JMX_REGEX" for i in conversion.items)
            blockers.update(i["code"] for i in conversion.issues if i["severity"] == "blocking")
    return {"files": files, "source_components": components, "jsr223_file_steps": steps,
            "jsr223_file_blockers": blockers}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("directory", type=Path)
    folder = cli.parse_args().directory
    if not folder.is_dir():
        cli.error("请选择本地JMX目录")
    print(json.dumps(verify(folder), ensure_ascii=False, indent=2))
