"""在同一离线步骤中按生成、绑定、提取和断言顺序登记检查。"""

from dataclasses import dataclass

from applications.autotest.services.autotest_runtime.datagram.value_adapter import expand_dataset_special_value
from applications.mcp.schemas.draft_schema import Verify
from .generated import fixture_value
from .rules import MISSING, read_rule, target_slot, value_type


@dataclass
class StepChecks:
    """保存本次步骤的位置、路径确定性及检查结果。"""

    script: dict
    step: dict
    path: tuple[int, ...]
    scope: bool
    scene: str
    checks: list[dict]

    @property
    def location(self) -> dict:
        """返回步骤在场景中的定位字段。

        :return: 场景键、步骤键和迭代序号
        """
        return {"scene_key": self.scene, "step_key": self.step["step_key"], "iteration_path": list(self.path)}

    def generate(self, verification: Verify, generated_path: dict, request: dict) -> dict:
        """按求值时机生成样例值并写入请求目标。

        :param verification: 验证参数和生成器样例
        :param generated_path: 已记录的求值位置
        :param request: 本步待渲染请求
        :return: 可供断言引用的生成值
        """
        fixtures = {}
        for generated in self.script.get("generated_values", []):
            evaluation = generated["evaluation"]
            when = evaluation["when"]
            ident = (self.script["script_key"], generated["value_key"])
            if when != "case_start" and self.step["step_key"] == evaluation.get("step_key"):
                generated_path[ident] = self.path if not self.scope else None
            origin_path = () if when == "case_start" else generated_path.get(ident)
            actual = (
                fixture_value(
                    generated, verification.generator_fixtures, self.script["script_key"], self.scene, origin_path
                )
                if origin_path is not None
                else MISSING
            )
            fixtures[generated["value_key"]] = actual
            for dest in (t for t in generated["targets"] if t["step_key"] == self.step["step_key"]):
                status = "unverified" if actual is MISSING or self.scope else "passed"
                if status == "passed":
                    try:
                        parent, field = target_slot(request, dest)
                        parent[field] = actual if dest["part"] == "body" else str(actual)
                    except ValueError:
                        status = "failed"
                self.checks.append(
                    {
                        **self.location,
                        "kind": "generation",
                        "value_key": generated["value_key"],
                        "status": status,
                    }
                )
        return fixtures

    def bind(self, bindings: list[dict], lookup: dict, inputs: dict, completed: dict, request: dict) -> None:
        """按当前路径追溯已完成步骤并应用变量绑定。

        :param bindings: 当前草稿的绑定规则
        :param lookup: 离线样例索引
        :param inputs: 场景输入
        :param completed: 已完成步骤的验证状态
        :param request: 本步待渲染请求
        :return: 无
        """
        rules = [
            b
            for b in bindings
            if b["to"]["step_key"] == self.step["step_key"] and b.get("decision", "selected") == "selected"
        ]
        for binding in rules:
            src = binding["from"]
            ancestry = [self.path[:depth] for depth in range(len(self.path), -1, -1)]
            origin = next(
                ((src.get("step_key"), p) for p in ancestry if (src.get("step_key"), p) in completed),
                None,
            )
            source = lookup.get((self.scene, *origin)) if origin else None
            result = (
                inputs.get(src.get("input_key"), MISSING)
                if "input_key" in src
                else read_rule(source, src)
                if source
                else MISSING
            )
            unverified_source = (
                (origin is None or completed.get(origin) != "passed")
                and "input_key" not in src
                or ("input_key" not in src and (not source or src["source"].split("_", 1)[0] not in source))
            )
            status = (
                "unverified"
                if self.scope or unverified_source or result is MISSING and "input_key" in src
                else "failed"
            )
            if origin is not None and completed.get(origin) == "failed":
                status = "failed"
            if (
                not self.scope
                and not unverified_source
                and result is not MISSING
                and value_type(result) == binding["value_type"]
            ):
                try:
                    container, field = target_slot(request, binding["to"])
                    container[field] = result if binding["to"]["part"] == "body" else str(result)
                    status = "passed"
                except ValueError:
                    status = "failed"
            self.checks.append(
                {**self.location, "kind": "binding", "binding_key": binding["binding_key"], "status": status}
            )

    def extract(self, sample: dict | None, variables: dict) -> None:
        """按样例提取并更新后续条件分支使用的变量。

        :param sample: 本步命中的样例
        :param variables: 脚本内共享的场景变量
        :return: 无
        """
        from applications.autotest.services.autotest_runtime.exchange.extractors import Extractors

        if self.scope and sample:
            self.checks.append({**self.location, "kind": "control_path", "status": "unverified"})
        for rule in (self.step.get("tcp") or {}).get("extract_variables", []):
            text = ((sample or {}).get("response") or {}).get("body")
            status = "unverified"
            variables.pop(rule["name"], None)
            if isinstance(text, str) and not self.scope:
                try:
                    variables[rule["name"]] = Extractors.extract_from_source(
                        source=rule["source"], expr=rule["expr"], range_type=rule.get("scope", "SOME"),
                        index=rule["index"], response_text=text,
                    )
                except ValueError:
                    status = "failed"
                else:
                    status = "passed"
            self.checks.append({**self.location, "kind": "extract", "name": rule["name"], "status": status})
        for rule in self.step.get("extracts", []):
            present = sample and rule["source"].split("_", 1)[0] in sample and not self.scope
            actual = read_rule(sample, rule) if present else MISSING
            # 缺样例或路径未知时不能用初值或上一轮提取值代替本轮结果。
            if actual is MISSING:
                variables.pop(rule["name"], None)
                status = "failed" if present else "unverified"
            else:
                variables[rule["name"]] = actual
                status = "passed"
            self.checks.append({**self.location, "kind": "extract", "name": rule["name"], "status": status})

    def compare(self, sample: dict | None, fixtures: dict, scenario: dict) -> None:
        """应用场景期望和生成值并使用原生比较器验证断言。

        :param sample: 本步命中的样例
        :param fixtures: 已解析的生成值
        :param scenario: 当前数据场景
        :return: 无
        """
        from applications.autotest.services.autotest_runtime.exchange.assert_compare import AssertionCompare

        for rule in self.step.get("assertions", []):
            status = "unverified"
            if sample and rule["source"].split("_", 1)[0] in sample and not self.scope:
                try:
                    actual = read_rule(sample, rule)
                    expected = (
                        fixtures.get(rule["expected_from"]["value_key"], MISSING)
                        if rule.get("expected_from")
                        else rule.get("expected")
                    )
                    expected = next(
                        (
                            expand_dataset_special_value(e["expected"])
                            for e in scenario.get("expectations", [])
                            if (e["script_key"], e["step_key"], e["assertion_key"])
                            == (self.script["script_key"], self.step["step_key"], rule["assertion_key"])
                        ),
                        expected,
                    )
                    if expected is not MISSING:
                        status = (
                            "passed"
                            if actual is not MISSING
                            and AssertionCompare.compare_assertion(actual, rule["op"], expected)
                            else "failed"
                        )
                except ValueError:
                    status = "failed"
            self.checks.append(
                {
                    **self.location,
                    "kind": "assertion",
                    "assertion_key": rule["assertion_key"],
                    "status": status,
                }
            )
