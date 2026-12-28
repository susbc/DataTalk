"""请求级关系计划与多路答案复核。模型只提供候选，不能决定哪条 SQL 获得执行授权。"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, replace
from contextlib import nullcontext

from ..chain.plan_messages import build_plan_messages, PLAN_HEADER
from ..chain.sql_chain import SQLGenerationChain
from ..chain import plan_schema
from ..utils.deadline import invoke_model, ainvoke_model
from .relation_proof import trace, conflicts
from ..utils.deadline import deadline_after, remaining_seconds
from ..utils.log_sanitizer import log_safe_exception
from .candidate_feedback import compare_candidate
from .candidate_plan import Candidate
from .candidate_selection import authorized_draft
from .plan_constraints import plan_conflicts
from .result_evidence import examine, Evidence
from .semantic_coverage import Coverage, audit, plain_feedback_sql, preserves
from .structured_plan import compile_detailed, valid_grain
from . import model_routing
from .value_contract import aligned_values, window_input
from .scope_recovery import scope_preserves, lift_window_filter

_BROKEN = {"binding", "window_scope", "aggregate_scope"}
# Only application-defined categories may go back into another model prompt.
_DIAGNOSES = {
    "binding": "逐层核对列的来源，外层只能读取前一步实际投影的列名。",
    "window_scope": "窗口计算独立成层，先计算再过滤，不在 WHERE 或 HAVING 调用窗口。",
    "aggregate_scope": "先对主体聚合，再在新的一层对结果进行统计。",
    "unsupported": "使用简短的标准 SELECT、CASE 和窗口表达式，避免方言扩展。",
    "width": "仅投影明确要求的列，避免额外返回中间统计值。",
    "cardinality": "一对多连接会复制被求和的值。先按关联键汇总或去重，确保每笔金额只算一次。",
    "lineage": "逐层追踪返回值的物理来源，条件或排序中出现目标字段不能替代投影。",
    "join": "关联键必须反映业务关系并连接左右来源，区分主体键和订单、商品、账号。",
    "grain": "逐层核对粒度，明细字段不可与未分组的聚合混用。先聚合再开窗。",
    "outputs": "给中间计算列起唯一别名，将下一层需要的键逐个投影。",
    "projection": "投影只写当前作用域的标量、聚合或窗口表达式，子查询移成独立层。",
    "fields": "请按最终列清单逐一确认来源和顺序，不用排序列代替返回列。",
    "compile": "按最少的必要层次重新推导，注意表别名、分组键和输出列。",
}


def _complexity(intent, contract):
    """统计独立约束类型，无问句白名单。小查询有明确缺口时也可按需升级。"""
    ir = intent.ir
    levels = set(ir.operations) | set(contract.operations if contract else ())
    return sum(
        (
            bool(intent.windows),
            intent.keep_empty,
            bool(intent.qualifications),
            intent.ratio,
            len(levels) >= 2,
            len(ir.predicates) >= 2,
            len(ir.outputs) >= 4,
            len(ir.dimensions) >= 2,
            bool(contract and len(contract.measures) >= 2),
        )
    )


@dataclass
class _Answer:
    result: dict
    path: str
    report: Coverage
    evidence: Evidence

    @property
    def broken(self):
        return not self.result["validation"]["valid"] or self.report.outcome in _BROKEN

    @property
    def gaps(self):
        return set(self.report.missing) | set(self.evidence.missing)

    @property
    def facts(self):
        return set(self.report.covered) | set(self.evidence.covered)


def _budget_available():
    budget = remaining_seconds()
    return budget is None or budget >= 3.0


def safe_replacement(original, proposed, report, dialect, schema):
    """绑定失败只授权修正未能定位的列，不能把错误当作重写其他口径的依据。"""
    binding = report.outcome == "binding" or "binding" in report.missing
    if binding:
        return valid_grain(proposed, dialect, schema, original=original)
    if report.outcome in ("window_scope", "aggregate_scope"):
        return scope_preserves(original, proposed, dialect, schema, report)
    return preserves(original, proposed, dialect, report)


class Branches:
    """同一请求的计划可先生成，也可以在执行发现缺口后再生成。不得与其他请求共享。"""

    @classmethod
    def start(cls, generator, ctx, plan):
        try:
            cfg = generator.config
            dialect = generator._parse_dialect(ctx["detected_dialect"])
            if (
                not plan.intent
                or plan.candidate
                or not isinstance(generator.sql_chain, SQLGenerationChain)
                or generator.correctness_pipeline is not None
                or ctx.get("live_revision")
                or not cfg.get("sql_model_planning", True)
                or not cfg.get("sql_feedback_retry", True)
                or not cfg.get("sql_validation_enabled", True)
                or not cfg.get("sql_scope_enforcement", True)
                or dialect not in {"mysql", "sqlite", "hive"}
                or not _budget_available()
            ):
                return
            return cls(generator, ctx, plan, dialect)
        except Exception as exc:
            log_safe_exception("model_plan_init", exc)

    def __init__(self, generator, ctx, plan, dialect):
        self.generator = generator
        self.chain = generator.sql_chain
        self.question = plan.intent.question
        self.plan = plan
        self.dialect = dialect
        self.schema = ctx["schema_info"]
        self.limit = generator.config.get("sql_max_length", 2000)
        self.blocked = generator.config.get("sql_blocked_tables")
        self.prompt = generator._prompt_schema(
            ctx.get("prompt_schema", self.schema), dialect, self.blocked
        )
        visible = ctx.get("visible_table_names")
        self.names = [
            t["table_name"]
            for t in self.prompt["tables"]
            if t.get("table_name") and (visible is None or t["table_name"] in visible)
        ]
        self.structured = generator.config.get(
            "sql_plan_schema", True
        ) and plan_schema.supports_format(self.chain.llm)
        self.level = _complexity(plan.intent, plan.contract)
        self.record = {"routes": [], "selected": "direct", "reason": "no_gain"}
        self.compiled = None
        self.started = False
        self.dynamic = bool(
            self.names
            and generator.config.get("sql_model_routing", True)
            and not generator.config.get("sql_preplan", False)
            and model_routing.eligible(self.chain.llm)
        )
        self.route = (
            {"primary": model_routing.SMALL, "reason": "standard"} if self.dynamic else None
        )

    def direct(self, kwargs):
        if self.dynamic and model_routing.needs_large(self.plan.goal):
            strong = model_routing.upgrade(self.chain)
            if strong:
                self.chain = strong
                self.route.update(primary=model_routing.LARGE, reason="complexity")
                advice = self.plan.goal.advice(self.names)
                if advice and not kwargs.get("semantic_context"):
                    kwargs["semantic_context"] = " ".join(advice[:5])
            else:
                self.route.update(reason="unavailable")
        return self.chain

    def retry_chain(self, result, before, request):
        """先尝试把窗口限制移到正确层，需重生成时只选择一个模型。"""
        if not self.dynamic:
            return self.generator.sql_chain
        if before.outcome == "window_scope" and self._lift(result):
            return
        if set(before.missing) & {
            "threshold",
            "binding",
            "aggregate_scope",
            "join",
            "fields",
            "fee",
            "decimal",
            "weighted",
            "width",
            "lineage",
        }:
            if self.route["primary"] == model_routing.SMALL:
                self._feedback_model()
            if self.plan.goal:
                advice = self.plan.goal.advice(self.names)
                request["advice"] = tuple(dict.fromkeys((*request["advice"], *advice)))[:6]
        self.route["secondary"] = self.chain.llm.model
        return self.chain

    def _feedback_model(self):
        # 初稿已经使用大模型时不再追加同一任务。小模型有明确缺口才升级。
        if not self.dynamic:
            return True
        if self.route["primary"] == model_routing.LARGE:
            return False
        if strong := model_routing.upgrade(self.chain):
            self.chain = strong
            self.route["secondary"] = model_routing.LARGE
        return True

    def _messages(self, solve=False, diagnoses=()):
        if not self.names or not _budget_available():
            return
        goal = self.plan.goal
        if goal:
            diagnoses = (*diagnoses[:1], *goal.advice(self.names), *diagnoses[1:])
        return build_plan_messages(
            self.question,
            self.dialect,
            self.prompt,
            self.names,
            self.plan.contract,
            self.chain.prompt_max_length,
            solve=solve,
            diagnoses=diagnoses,
            structured=self.structured,
        )

    def _plan(self, diagnoses=()):
        self.started = True
        required = plan_schema.stages(self.plan.intent) if self.structured else ()
        if required:
            self.record["required_grains"] = list(required)
            sequence = (
                "按顺序至少包含以下 grain 阶段，允许在其间增加必要步骤。"
                + " → ".join(required)
                + "。"
            )
            diagnoses = (sequence, *self.plan.intent.guidance()[:1], *diagnoses)
        messages = self._messages(diagnoses=diagnoses)
        if messages:
            self.record["format"] = "json_schema" if self.structured else "prompt"
            raw = yield messages
            if raw is None:
                self.record["plan_failure"] = True
                return
            if self.structured and not plan_schema.accepts(raw):
                self.record.update(compiled=False, schema_rejected=True)
                return
            if required and not plan_schema.ordered(raw, required):
                self.record.update(compiled=False, stage_rejected=True)
                return
            goal = self.plan.goal
            report = compile_detailed(
                raw, self.dialect, self.schema, self.names, grain=goal.grain if goal else ()
            )
            self.record["compilation"] = report.record()
            self.compiled = report.candidate
            self.record["compiled"] = bool(self.compiled)

    def before(self):
        # 默认只在已知缺口上规划。预规划保留为模型对照选项。
        if not self.generator.config.get("sql_preplan", False):
            return
        remaining = remaining_seconds()
        intent = self.plan.intent
        layered = intent.ratio or intent.windows or self.level >= 5
        if layered and self.level >= 3 and (remaining is None or remaining >= 30):
            yield from self._plan()

    def _observe(self, result, path):
        report = audit(
            self.plan.intent,
            result,
            self.schema,
            self.dialect,
            self.names,
            result["allowed_schemas"],
            self.blocked,
            self.limit,
            self.plan.contract,
            goal=self.plan.goal,
        )
        if not report:
            return
        evidence = (
            examine(self.question, result["sql"], self.dialect, self.schema, self.names)
            if report.outcome == "ok"
            else Evidence()
        )
        return _Answer(result, path, report, evidence)

    def _check(self, base, sql, path):
        entry = dict(path=path, outcome="compile" if path == "plan" else "no_sql")
        self.record["routes"].append(entry)
        if not sql:
            return
        entry["outcome"] = "validation"
        if not authorized_draft(
            sql, self.dialect, self.names, base["allowed_schemas"], self.blocked, self.limit
        ):
            return
        alternate = {
            k: base[k]
            for k in ("allowed_tables", "allowed_schemas", "target_database_id")
            if k in base
        }
        alternate.update(status="success", sql=sql)
        self.generator._validate_single_candidate(
            alternate,
            self.dialect,
            base["allowed_tables"],
            base["allowed_schemas"],
            visible_table_names=self.names,
            schema_info=self.schema,
            user_query=self.question,
            allow_adjustment=False,
        )
        validation = alternate.get("validation") or {}
        if not validation.get("valid"):
            return
        if path != "plan" and not valid_grain(sql, self.dialect, self.schema):
            entry["outcome"] = "grain"
            return
        proof = trace(sql, self.schema, self.dialect)
        if proof:
            entry["lineage"] = proof.record()
        if proof and (proof.unsafe or conflicts(proof, self.plan.contract)):
            entry["outcome"] = "cardinality" if proof.unsafe else "lineage"
            return
        if plan_conflicts(self.question, sql, self.dialect):
            entry["outcome"] = "conflict"
            return
        a = self._observe(alternate, path)
        if not a:
            return
        entry.update(outcome=a.report.outcome, missing=sorted(a.gaps), columns=a.report.width)
        if a.report.outcome != "ok" or a.gaps or not a.report.width:
            return
        candidate = Candidate(sql, "", a.report.width)
        check = compare_candidate(
            self.schema, self.dialect, candidate, None, allowed_tables=self.names
        )
        if not check.accept:
            entry["outcome"] = "probe"
            return
        entry["eligible"] = True
        entry["confirmed"] = sorted(a.facts)
        validation["semantic_coverage"] = a.report.record()
        return a

    def _proof(self, prior, new):
        # A failed binding cannot be preserved. Every replacement still requires fresh
        # authorization, column binding, complete constraints and two successful executions.
        if prior.broken:
            # 允许替换无法绑定的投影，但不能据此丢失已有的来源、筛选或结果限制。
            if not safe_replacement(
                prior.result["sql"], new.result["sql"], prior.report, self.dialect, self.schema
            ):
                return
            return "execution"
        if prior.report.outcome != "ok":
            return
        if not prior.gaps:
            match = compare_candidate(
                self.schema,
                self.dialect,
                Candidate(new.result["sql"], "", new.report.width),
                prior.result["sql"],
                allowed_tables=self.names,
                ordered=self.plan.ordered,
            )
            if match.original == match.alternative == "ok":
                self.record["comparison"] = "different" if match.accept else "no_difference"
            return
        if not prior.gaps <= new.facts or not prior.facts <= new.facts:
            return
        if not preserves(
            prior.result["sql"],
            new.result["sql"],
            self.dialect,
            replace(prior.report, missing=tuple(sorted(prior.gaps))),
        ):
            return
        v = prior.result["validation"]
        if set(new.result["validation"].get("business_warnings", ())) - set(
            v.get("business_warnings", ())
        ):
            return
        check = compare_candidate(
            self.schema,
            self.dialect,
            Candidate(new.result["sql"], "", new.report.width),
            prior.result["sql"],
            allowed_tables=self.names,
            ordered=self.plan.ordered,
        )
        if check.accept:
            return "constraints"

    def _align(self, result, existing):
        # 从已授权原稿中局部替换有直接证据的值，或纠正组内取首。不重写其他子句。
        if existing.get("probe") != "ok" or set(existing.get("missing", ())) - {"per_group"}:
            return False
        repair = aligned_values(
            self.question, result["sql"], self.dialect, self.schema, self.plan.contract
        )
        if not repair:
            return False
        sql, evidence = repair
        alt = self._check(result, sql, "aligned")
        if not alt or not set(existing.get("covered", ())) <= alt.facts:
            return False
        outcome = compare_candidate(
            self.schema,
            self.dialect,
            Candidate(sql, "", alt.report.width),
            result["sql"],
            allowed_tables=self.names,
            ordered=self.plan.ordered,
        )
        if not outcome.accept or outcome.original != "ok":
            return False
        if set(alt.result["validation"].get("business_warnings", ())) - set(
            result["validation"].get("business_warnings", ())
        ):
            return False
        self.record.update(
            selected="aligned",
            reason="contract",
            evidence=evidence,
            comparison="different",
            before="ok",
        )
        alt.result["validation"]["business_adjustments"] = [
            "按题面明确的取值、维度来源或组内次序修正原查询，经两组试算确认差异。"
        ]
        result.update(alt.result, plan_review=self.record)
        return True

    def _lift(self, result):
        normalized, evidence = window_input(self.question, result["sql"], self.dialect)
        sql = lift_window_filter(normalized, self.dialect)
        if not sql:
            return
        prior = self._observe(result, "direct")
        alt = self._check(result, sql, "lift")
        if (
            not alt
            or not prior
            or not scope_preserves(normalized, sql, self.dialect, self.schema, prior.report)
        ):
            return
        if (
            not prior.facts <= alt.facts
            or not prior.gaps - {"validation", "window_scope"} <= alt.facts
        ):
            return
        self.record.update(
            selected="lift",
            reason="scope",
            evidence=evidence,
            before=prior.report.outcome,
            missing=sorted(prior.gaps),
        )
        alt.result["validation"]["business_adjustments"] = [
            (
                "先校正标记值或窗口边界，再分层核对字段、筛选和排序。"
                if evidence
                else "将窗口取值与对窗口结果的筛选分层，并比对来源、投影、条件和排序。"
            )
        ]
        result.pop("error", None)
        result.update(alt.result, plan_review=self.record)
        return True

    def _recover(self, result):
        # 仅在主路输出无法提取时补救。明确缺少条件、拒绝访问和无效 SQL 不能走该分支。
        # 提取失败可能是非查询语句或拒绝信号。只在缺失输出、短的无代码文本时尝试独立候选。
        raw = (result.get("raw_response") or "").strip()
        if len(raw) > 240 or re.search(
            r"[a-zA-Z0-9_`<>;#/*]|禁止|不允许|拒绝|权限|不足|补充|缺少|不支持|无法确定|删除|修改|更新",
            raw,
        ):
            return
        contract = self.plan.contract
        if (
            not contract
            or not contract.measures
            or contract.unresolved
            or not result.get("allowed_tables")
            or "allowed_schemas" not in result
        ):
            return
        if not self.started:
            if not self._feedback_model():
                return
            yield from self._plan()
        if "compiled" not in self.record:
            return
        result["plan_review"] = self.record
        self.record["before"] = "extraction_failed"
        candidate = self._check(result, self.compiled.sql if self.compiled else None, "plan")
        if not candidate and not self.dynamic:
            messages = self._messages(True, (_DIAGNOSES["compile"],))
            if not messages:
                return
            raw = yield messages
            sql = self.chain._extract_sql(raw) if raw else None
            candidate = self._check(result, plain_feedback_sql(sql, self.dialect), "solve")
        if not candidate:
            return
        if not all("source_" + m.field in candidate.facts for m in contract.measures):
            return
        if candidate.result["validation"].get("business_warnings"):
            return
        self.record.update(selected=candidate.path, reason="extraction")
        result.pop("error", None)
        candidate.result["validation"]["business_adjustments"] = [
            "主路未提取到 SQL，独立候选经字段来源、范围和两组试算核验后通过。"
        ]
        result.update(candidate.result)

    def review(self, result):
        if self.record["selected"] == "lift":
            return
        if self.names and result.get("status") == "extraction_failed" and not result.get("sql"):
            yield from self._recover(result)
            return
        v = result.get("validation")
        if (
            not self.names
            or not v
            or not result.get("sql")
            or v.get("candidate_feedback")
            or (result.get("feedback_retry") or {}).get("accepted")
            or not authorized_draft(
                result["sql"],
                self.dialect,
                self.names,
                result["allowed_schemas"],
                self.blocked,
                self.limit,
            )
        ):
            return
        existing = v.get("semantic_coverage") or {}
        if existing.get("probe") == "window_scope" and self._lift(result):
            return
        if v.get("valid") and self._align(result, existing):
            return
        trouble = not v.get("valid") or existing.get("missing") or existing.get("probe") in _BROKEN
        # 对短小的普通查询沿用现有的一次生成和可选一次纠错。
        if (
            not self.started
            and self.level < 2
            and not (len(self.question) >= 40 and (trouble or self.plan.intent.ir.outputs))
        ):
            return
        prior = self._observe(result, "direct")
        if not prior:
            return
        if not self.started and not prior.broken and not prior.gaps:
            return
        if not self.started:
            if (self.dynamic and result.get("feedback_retry")) or not self._feedback_model():
                return
            yield from self._plan(prior.report.guidance())
        if "compiled" not in self.record:
            return
        self.record.update(before=prior.report.outcome, missing=sorted(prior.gaps))
        result["plan_review"] = self.record
        proposed = self._check(result, self.compiled.sql if self.compiled else None, "plan")
        choices = []
        if proposed and (reason := self._proof(prior, proposed)):
            choices.append((reason, proposed))
        if (
            (not choices or self.generator.config.get("sql_compare_candidates", False))
            and not self.dynamic
            and (prior.broken or prior.gaps)
            # 已发起反馈重试和结构化规划时，不再为同一缺口生成第三个备选。
            and not (self.structured and result.get("feedback_retry"))
            and _budget_available()
        ):
            previous = self.record["routes"][-1]
            notes = [
                _DIAGNOSES[k]
                for k in (
                    self.record.get("compilation", {}).get("phase"),
                    prior.report.outcome,
                    previous["outcome"],
                    *previous.get("missing", ()),
                )
                if k in _DIAGNOSES
            ]
            messages = self._messages(True, (*prior.report.guidance(), *notes))
            if messages:
                raw = yield messages
                sql = self.chain._extract_sql(raw) if raw else None
                alt = self._check(result, plain_feedback_sql(sql, self.dialect), "solve")
                if alt and (reason := self._proof(prior, alt)):
                    choices.append((reason, alt))
        if not choices:
            return

        # 可用的查询有多个时先比较能证明的约束和告警。两份输出不同且无证据区分，
        # 若原稿可用就保留原稿；原稿不可执行时优先选经分层编译的受限方案。
        def quality(option):
            a = option[1]
            return (
                len(prior.facts & a.facts),
                len(a.facts),
                -len(a.result["validation"].get("business_warnings", ())),
            )

        choices.sort(key=quality, reverse=True)
        reason, best = choices[0]
        if len(choices) > 1:
            runner = choices[1][1]
            check = compare_candidate(
                self.schema,
                self.dialect,
                Candidate(best.result["sql"], "", best.report.width),
                runner.result["sql"],
                allowed_tables=self.names,
                ordered=self.plan.ordered,
            )
            if check.original == check.alternative == "ok":
                self.record["comparison"] = "different" if check.accept else "no_difference"
            else:
                self.record["comparison"] = "unknown"
            if (
                quality(choices[0]) == quality(choices[1])
                and not prior.broken
                and self.record["comparison"] != "no_difference"
            ):
                self.record["reason"] = "ambiguous"
                return
        self.record.update(selected=best.path, reason=reason)
        best.result["validation"]["business_adjustments"] = [
            "独立关系计划经两组试算和约束复核后通过。"
            if best.path == "plan"
            else "根据执行诊断重新生成，并独立核对来源和结果。"
        ]
        result.pop("error", None)
        result.update(best.result)

    def _time_budget(self, stage):
        # 预规划不可耗尽直出的时限。嵌套请求离开后必须恢复原来的截止时间。
        budget = remaining_seconds()
        if budget is None:
            return nullcontext()
        return deadline_after(budget * (0.35 if stage == self.before else 0.8))

    def run(self, stage, *args):
        try:
            steps = stage(*args)
            messages = next(steps)
            while True:
                try:
                    with self._time_budget(stage):
                        if self.structured and messages[0].content.startswith(PLAN_HEADER + "。"):
                            answer = invoke_model(plan_schema.constrained(self.chain.llm), messages)
                        else:
                            answer = self.chain._invoke_llm_with_retry(messages, max_retries=0)
                    content = answer.content
                except Exception as exc:
                    log_safe_exception("independent_candidate", exc)
                    content = None
                messages = steps.send(content)
        except StopIteration:
            return
        except Exception as exc:
            log_safe_exception("model_plan", exc)

    async def arun(self, stage, *args):
        def advance(value):
            try:
                return steps.send(value)
            except StopIteration:
                return None

        async def step(value):
            if self.dynamic:
                return await asyncio.to_thread(advance, value)
            return advance(value)

        try:
            steps = stage(*args)
            messages = await step(None)
            while messages:
                try:
                    with self._time_budget(stage):
                        if self.structured and messages[0].content.startswith(PLAN_HEADER + "。"):
                            answer = await ainvoke_model(
                                plan_schema.constrained(self.chain.llm), messages
                            )
                        else:
                            answer = await self.chain._ainvoke_llm_with_retry(
                                messages, max_retries=0
                            )
                    content = answer.content
                except Exception as exc:
                    log_safe_exception("independent_candidate", exc)
                    content = None
                messages = await step(content)
        except Exception as exc:
            log_safe_exception("model_plan_async", exc)
