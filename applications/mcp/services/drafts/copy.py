"""将当前授权的已保存用例映射为独立脚本草稿。"""

import asyncio
from copy import deepcopy
from typing import Any

from pydantic import ValidationError

from .rules import digest, issue, step_entries
from applications.mcp.schemas.step_schema import TCP_NATIVE_FIELDS, Tcp
from applications.mcp.schemas.draft_schema import NewDraft, dump
from applications.mcp.errors import ToolError


def definition_digest(tree: list[dict], variables: list[dict] | None) -> str:
    """对当前执行树与会话初值生成稳定摘要。

    :param tree: 平台树形序列化结果
    :param variables: 已落库的会话变量
    :return: 完整树定义的摘要
    """
    normalized = deepcopy(tree)
    pending = list(normalized)
    while pending:
        node = pending.pop()
        for key in ("case", "quote_case"):
            if isinstance(node.get(key), dict):
                node[key] = {
                    k: v
                    for k, v in node[key].items()
                    if k
                    in (
                        "case_id",
                        "case_code",
                        "case_name",
                        "case_type",
                        "case_project",
                        "session_variables",
                        "session_transfer",
                    )
                }
        pending.extend(node.get("children") or [])
        pending.extend(node.get("quote_steps") or [])
        for branch in node.get("branch_items") or []:
            pending.extend(branch.get("branch_children") or [])
    return digest([normalized, variables or []])


def native_pairs(values: list[dict]) -> dict:
    """转换有唯一键的原生参数行。

    :param values: 原生请求头或查询参数
    :return: 可编辑的键值映射
    :raises ToolError: 重复参数无法无损表达
    """
    result = {}
    for row in values or []:
        key = row.get("key")
        if not isinstance(key, str) or key in result:
            raise ToolError("UNSUPPORTED_COPY", "暂时无法无损复制含重复键的请求参数")
        result[key] = row.get("value")
    return result


def copy_node(node: dict, old: dict, diagnostics: list[dict], definitions: dict) -> dict:
    """还原已保存节点的业务字段与有序分支。

    :param node: 已授权原生步骤树
    :param old: 历史发布的可用环境与公共接口对应信息
    :param diagnostics: 无法直接迁移的配置
    :param definitions: 当前正式步骤对应的稳定键
    :return: 单个草稿步骤
    """
    step_id = node["step_id"]
    key = definitions.get(step_id, "step_" + str(step_id))
    formats = {
        "HTTP请求": "http",
        "TCP请求": "tcp",
        "引用接口": "public_api_ref",
        "等待控制": "wait",
        "循环结构": "loop",
        "条件分支": "if",
    }
    kind = formats.get(node["step_type"])
    if not kind:
        raise ToolError(
            "UNSUPPORTED_COPY",
            "当前步骤类型无法无损复制",
            {"step_id": step_id, "step_type": node["step_type"]},
        )
    step = {
        "step_key": key,
        "name": node["step_name"],
        "kind": kind,
        "skipped": bool(node.get("step_is_skipped")),
    }
    if node.get("data_source_id"):
        diagnostics.append(issue("DATA_SOURCE_COPY_REQUIRED", "复制源包含独立数据矩阵，请明确迁移范围", key))
    if any(
        node.get(k)
        for k in (
            "code",
            "defined_variables",
            "session_variables",
            "database_operates",
            "request_form_file",
            "request_form_data",
        )
    ) or (kind != "tcp" and node.get("request_port")):
        raise ToolError("UNSUPPORTED_COPY", "原生节点包含无法无损复制的执行字段", {"step_id": step_id})
    if kind in {"http", "public_api_ref"}:
        if kind == "public_api_ref":
            step["asset_case_id"] = node["quote_case_id"]
        else:
            mode = node.get("request_args_type") or "none"
            forms = {
                "json": "json",
                "raw": "text",
                "xml": "xml",
                "none": "none",
                "x-www-form-urlencoded": "form_urlencoded",
            }
            if mode not in forms:
                raise ToolError("UNSUPPORTED_COPY", "暂时无法复制当前原生请求类型", {"step_id": step_id})
            req = {
                "method": node["request_method"],
                "url": node["request_url"],
                "body_kind": forms[mode],
                "headers": native_pairs(node.get("request_header")),
                "query": native_pairs(node.get("request_params")),
            }
            if mode != "none":
                req["body"] = node.get(
                    {
                        "json": "request_body",
                        "raw": "request_text",
                        "xml": "request_text",
                        "x-www-form-urlencoded": "request_form_urlencoded",
                    }[mode]
                )
                if mode == "x-www-form-urlencoded" and isinstance(req["body"], list):
                    req["body"] = [{"key": r["key"], "value": r.get("value")} for r in req["body"]]
            step.update(request=req, project_id=node["request_project_id"])
            previous = old.get(key, {})
            if previous.get("asset_case_id"):
                step["asset_case_id"] = previous["asset_case_id"]
            if previous.get("env_ref", {}).get("config_mode") == node.get("request_config_mode"):
                step["env_ref"] = previous["env_ref"]
        sources = {
            "request json": "request_json",
            "response json": "response_json",
            "request xml": "request_xml",
            "response xml": "response_xml",
            "response status": "response_status",
            "response headers": "response_headers",
            "request headers": "request_headers",
        }
        for field, label in (("extract_variables", "extracts"), ("assert_validators", "assertions")):
            rules = []
            for row in node.get(field) or []:
                source = sources.get((row.get("source") or "").lower())
                if not source or (field == "assert_validators" and source.endswith("_xml")):
                    raise ToolError(
                        "UNSUPPORTED_COPY", "暂时无法无损复制该提取或断言来源", {"step_id": step_id}
                    )
                expr = "$" if str(row.get("scope")).upper() == "ALL" else row.get("expr")
                item = {"source": source, "expr": expr}
                if field == "extract_variables":
                    item["name"] = row["name"]
                    item["scope"] = (row.get("scope") or "SOME").upper()
                    if item["scope"] != "ALL" and row.get("index") is not None:
                        item.update(match="index", index=row["index"])
                else:
                    item.update(
                        assertion_key=row["name"], op=row["operation"], expected=row.get("except_value")
                    )
                rules.append(item)
            if rules:
                step[label] = rules
    elif kind == "tcp":
        if node.get("assert_validators"):
            raise ToolError("UNSUPPORTED_COPY", "复制失败, TCP步骤含暂不支持的断言")
        fields = {field: node[field] for field in TCP_NATIVE_FIELDS if node.get(field) is not None}
        try:
            step.update(tcp=dump(Tcp.model_validate(fields)), project_id=node["request_project_id"])
        except ValidationError as exc:
            raise ToolError("UNSUPPORTED_COPY", "复制失败, TCP报文或提取规则超出支持范围") from exc
        # 原生步骤只保存逻辑标识，不能据此在多个环境间推断原绑定。
        previous = old.get(key, {})
        env = previous.get("env_ref")
        if (
            env and previous.get("project_id") == step["project_id"]
            and env["config_mode"] == node.get("request_config_mode")
        ):
            step["env_ref"] = env
    elif kind == "wait":
        step["seconds"] = node["wait"]
    elif kind == "loop":
        loop = {"mode": node["loop_mode"]}
        if node.get("loop_on_error"):
            loop["on_error"] = node["loop_on_error"]
        for prop, target in (
            ("maximums", "count"),
            ("conditions", "condition"),
            ("iterable", "iterable"),
            ("interval", "interval"),
            ("timeout", "timeout"),
            ("index", "index_var"),
            ("key", "key_var"),
            ("value", "value_var"),
        ):
            if node.get("loop_" + prop) is not None:
                loop[target] = node["loop_" + prop]
        step.update(
            loop=loop,
            children=[copy_node(n, old, diagnostics, definitions) for n in node.get("children") or []],
        )
    elif kind == "if":
        step["branches"] = [
            {
                "branch_key": "branch_" + str(i + 1),
                "type": arm["branch_type"],
                "condition": arm.get("branch_conditions"),
                "steps": [
                    copy_node(n, old, diagnostics, definitions) for n in arm.get("branch_children") or []
                ],
            }
            for i, arm in enumerate(node.get("branch_items") or [])
        ]
    return step


async def copy_case(ctx: Any, args: dict) -> dict:
    """读取授权的当前用例并生成新草稿。

    :param ctx: 用户上下文
    :param args: 已校验的复制命令
    :return: 新的独立草稿预览
    """
    from .state import create, get_draft

    case_id = args["case_id"]
    await ctx.check_project(args["project_id"])
    case, tree = await asyncio.gather(
        ctx.api("GET", "/yk/autotest/case/get", params={"case_id": case_id}),
        ctx.api("GET", "/yk/autotest/step/tree", params={"case_id": case_id}),
    )
    if case.get("case_id") != case_id or str(case.get("case_version")) != str(args["expected_case_version"]):
        raise ToolError("CASE_VERSION_CONFLICT", "复制失败, 正式用例版本已变化")
    source_project = case["case_project"]["project_id"]
    await ctx.check_project(source_project)
    pub = await ctx.store.get("case_publication", str(case_id))
    previous, ids = {}, {}
    if pub:
        mapped = next(row for row in pub["cases"] if row["case_id"] == case_id)
        previous_draft = await get_draft(ctx, pub["draft_id"], pub["revision"])
        previous_script = next(s for s in previous_draft["scripts"] if s["script_key"] == mapped["script_key"])
        ids = {row["step_id"]: row["step_key"] for row in mapped["step_map"]}
        previous = {s["step_key"]: s for _, s, _ in step_entries([previous_script])}
        if mapped.get("native_digest") == definition_digest(tree, case.get("session_variables")):
            if mapped.get("matrix_digests"):
                matrices = await ctx.api(
                    "GET", "/yk/autotest/data_source/get_by_case_step", params={"case_id": case_id}
                )
                actual = {
                    r["step_code"]: digest([r["dataset_names"], r["dataset"], r["dataframe"], r["axis"]])
                    for r in matrices
                }
                if actual != mapped["matrix_digests"]:
                    raise ToolError("SOURCE_MATRIX_CHANGED", "原生数据矩阵已修改，请先核对当前来源")
            spec = deepcopy(previous_script)
            for _, step, _ in step_entries([spec]):
                step.pop("database_operation", None)
            spec.update(
                name=args["name"],
                project_id=args["project_id"],
                case_attr=case.get("case_attr"),
                tag_ids=[t["tag_id"] for t in case.get("case_tags", [])],
            )
            key = spec["script_key"]
            bindings = []
            inputs = deepcopy(previous_draft["inputs"])
            for item in previous_draft["bindings"]:
                if item["to"]["script_key"] != key:
                    continue
                binding = deepcopy(item)
                if binding["from"].get("script_key", key) != key:
                    # 单份副本需要显式补齐原来由其他脚本提供的输入。
                    input_key = "copy_" + digest(binding["from"])[:20]
                    binding["from"] = {"input_key": input_key}
                    if not any(i["input_key"] == input_key for i in inputs):
                        inputs.append(
                            {"input_key": input_key, "value_type": binding["value_type"], "required": True}
                        )
                bindings.append(binding)
            return await create(
                ctx,
                NewDraft.model_validate(
                    {
                        "request_id": args["request_id"],
                        "draft_only": args.get("draft_only", False),
                        "employee_no": args.get("employee_no"),
                        "project_id": args["project_id"],
                        "scripts": [spec],
                        "inputs": inputs,
                        "bindings": bindings,
                        "scenarios": previous_draft.get("scenarios", [])
                        if previous_draft["mode"] == "single"
                        else [],
                    },
                    context={"jmeter_import": True},
                ),
            )
    diagnostics = []
    nodes = [copy_node(node, previous, diagnostics, ids) for node in tree if node.get("step_id")]
    if case.get("case_type") == "公共接口" and len(nodes) == 1 and nodes[0]["kind"] == "http":
        nodes[0]["asset_case_id"] = case_id
    spec = {
        "script_key": "copied_case",
        "name": args["name"],
        "project_id": args["project_id"],
        "tag_ids": [t["tag_id"] for t in case.get("case_tags", []) if t.get("tag_id")],
        "case_attr": case.get("case_attr"),
        "steps": nodes,
        "session_variables": [
            {k: v for k, v in row.items() if k in {"key", "value", "desc"}}
            for row in case.get("session_variables") or []
        ],
    }
    if case.get("session_transfer") == "启用":
        diagnostics.append(
            issue(
                "SESSION_TRANSFER_COPY_REQUIRED",
                "源用例开启场景间变量继承，请明确场景迁移范围",
                "copied_case",
            )
        )
    return await create(
        ctx,
        NewDraft.model_validate(
            {
                "request_id": args["request_id"], "employee_no": args.get("employee_no"),
                "draft_only": args.get("draft_only", False),
                "project_id": args["project_id"], "scripts": [spec],
            }
        ),
        import_issues=diagnostics,
    )
