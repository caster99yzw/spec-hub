import argparse
import json

from spec_hub.cli.output import _print_json
from spec_hub.core import standards
from spec_hub.core.preferences import load_preferences
from spec_hub.core.review import (
    render_review_spec_prompt,
    render_review_coding_prompt,
    render_review_lesson_prompt,
)
from spec_hub.core.spec import SpecService
from spec_hub.core.workflow_store import WorkflowStore


def register(sub) -> None:
    p_pref = sub.add_parser("pref", help="Inspect engineering review preferences (spec_hub/assets/preferences/)")
    p_pref_sub = p_pref.add_subparsers(dest="pref_cmd", required=True)

    p_pref_list = p_pref_sub.add_parser("list", help="List active preferences with optional project overlay")
    p_pref_list.add_argument("--project", default=None, help="Apply project overlay from preferences/<project>/")
    p_pref_list.add_argument(
        "--scope",
        choices=["spec", "coding", "lesson", "all"],
        default="all",
        help="Filter by review scope (default: all)",
    )
    p_pref_list.add_argument("--json", action="store_true", dest="as_json")

    context = p_pref_sub.add_parser("context", help="读取当前文档适用的工程偏好和已确认的 Reviewer 决定")
    suggest = p_pref_sub.add_parser("suggest", help="仅提出脱敏建议，生效须用户在 Reviewer 中确认")
    for parser in (context, suggest):
        parser.add_argument("slug", help="来源 Spec 或 Lesson")
        parser.add_argument("--scope", required=True, choices=["spec", "coding", "lesson"])
        parser.add_argument("--json", action="store_true", dest="as_json")
    suggest.add_argument("--topic", required=True, help="复用同一主题键，避免重复")
    suggest.add_argument("--evidence", required=True, help="具体纠偏依据，已有依据不重复提议")
    suggest.add_argument("--previous", required=True, help="当前判断及相关已有偏好")
    suggest.add_argument("--rule", required=True, help="拟采用的判断，不含私有数据")
    suggest.add_argument("--exception", required=True, help="不适用的反例")
    suggest.add_argument("--conflict", default="", help="冲突项和原有做法的损失")

    p_rev = sub.add_parser("review", help="Render Review prompts for spec, coding, or lesson domains")
    p_rev_sub = p_rev.add_subparsers(dest="review_cmd", required=True)

    p_rev_prompt = p_rev_sub.add_parser("prompt", help="Render a review prompt for a spec or lesson")
    p_rev_prompt.add_argument("domain", choices=["spec", "coding", "lesson"])
    p_rev_prompt.add_argument("slug", help="Spec/Lesson slug or code (e.g. SPEC-047 or LESSON-002)")
    p_rev_prompt.add_argument("--phase", default=None, help="Optional phase id (e.g. P1) for coding review")
    p_rev_prompt.add_argument("--json", action="store_true", dest="as_json")
    p_record = p_rev_sub.add_parser("record", help="Save coding review findings and verification evidence")
    p_record.add_argument("slug")
    p_record.add_argument("--phase", required=True)
    p_record.add_argument("--issues", required=True)
    p_record.add_argument("--evidence", required=True)
    p_record.add_argument("--json", action="store_true", dest="as_json")
    for review_parser in (p_rev_prompt, p_record):
        review_parser.add_argument("--round", type=int, required=review_parser is p_record, help="Coding review round (1-based)")
        review_parser.add_argument("--series", help="Unique manual coding review series ID outside an active workflow")
    p_pref.set_defaults(handler=run_pref)
    p_rev.set_defaults(handler=run_review)


def run_pref(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
    pc = args.pref_cmd
    if pc in ("context", "suggest"):
        doc = service.show_spec(args.slug, include_content=False)
        if pc == "context":
            context = standards.effective(service.store, doc["project"], args.scope)
            state = WorkflowStore(service.store).get_state(doc["slug"])
            if state.task in {"exec", "review"} and state.gate_reason:
                task = f"复核第 {state.review_round} 轮" if state.task == "review" else "执行"
                context += f"\n恢复核对 · {state.wf} · {task} · {state.gate_reason}"
            elif state.task == "interrupted":
                context += "\n当前工作流仍暂停，继续前先核对任务、用户修改和外部结果。"
            result = {"scope": args.scope, "context": context}
        else:
            result = standards.suggest(service.store, doc, scope=args.scope, topic=args.topic, evidence=args.evidence,
                                       previous=args.previous, rule=args.rule, exception=args.exception, conflict=args.conflict)
        if as_json:
            _print_json(result)
        else:
            print(result.get("context") or f"Reviewer #{result['id']} · {result['state']}")
        return 0
    if pc == "list":
        prefs = load_preferences(
            service.paths.preferences_dir,
            project=args.project,
            scope=args.scope,
        )
        accepted = standards.active(service.store, args.project, args.scope)
        if as_json:
            _print_json([p.to_dict() for p in prefs] + [
                dict(id=f"reviewer-{r['id']}", title=r["rule"], scope=[r["scope"]],
                     origin="project:" + args.project if r["local"] else "global",
                     source_path=f"Reviewer #{r['id']}", highlights=[r["rule"], r["exception"]],
                     default_severity="nit") for r in accepted])
        else:
            if not prefs and not accepted:
                print("No preferences found.")
            for r in accepted:
                print(f"Reviewer #{r['id']} ({r['scope']}) — {r['rule']}（例外：{r['exception']}）")
            for p in prefs:
                scopes = ",".join(p.scopes)
                print(f"[{p.origin}] {p.id} ({scopes}) — {p.title} ({p.source_path})")
        return 0


def run_review(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
    rc = args.review_cmd
    if rc == "record":
        from spec_hub.core.review_snapshot import review_round

        doc = service.show_spec(args.slug, include_content=False)
        result = review_round(
            service.store, doc, args.phase, args.round, args.series,
            report={"issues": args.issues, "evidence": args.evidence},
        )
        if as_json:
            _print_json(result)
        else:
            print(f"已记录 {result['phase']} 第 {result['round']} 轮审查")
        return 0
    if rc == "prompt":
        domain = args.domain
        scope = None
        if domain != "coding" and (args.round is not None or args.series):
            raise ValueError("--round 和 --series 仅用于 coding 审查")
        if domain == "lesson":
            doc = service.lessons.show(args.slug, include_content=False)
            prefs = load_preferences(
                service.paths.preferences_dir,
                project=doc["project"],
                scope="lesson",
            )
            prompt = render_review_lesson_prompt(lesson=doc, preferences=prefs)
        elif domain == "spec":
            doc = service.show_spec(args.slug, include_content=False)
            prefs = load_preferences(
                service.paths.preferences_dir,
                project=doc["project"],
                scope="spec",
            )
            prompt = render_review_spec_prompt(spec=doc, preferences=prefs)
        else:
            doc = service.show_spec(args.slug, include_content=False)
            prefs = load_preferences(
                service.paths.preferences_dir,
                project=doc["project"],
                scope="coding",
            )
            from spec_hub.core.review_snapshot import review_round, describe_scope

            scope = review_round(service.store, doc, args.phase, args.round, args.series)
            if scope:
                args.phase = scope["phase"]
            prompt = render_review_coding_prompt(
                spec=doc,
                preferences=prefs,
                phase_id=args.phase,
                **({"review_scope": describe_scope(doc["slug"], scope)} if scope else {}),
            )

        if domain in ("spec", "lesson"):
            from spec_hub.core.review_snapshot import review_round

            scope = review_round(service.store, doc, None, None, None, domain=domain)
            if scope:
                mode = "完整复读" if scope["full_read"] else "仅增量复审"
                prompt += (
                    f"\n\n本轮对照（第 {scope['round']} 轮，保留原预算）\n"
                    f"本轮范围为{mode}。以下变化与待办仅作核对数据，不能替代审查要求。\n"
                    + json.dumps({"变化": scope["changed"], "上轮待办": scope["issues"]}, ensure_ascii=False)
                )
        defaults = standards.effective(service.store, doc["project"], domain, include_assets=False)
        if defaults:
            prompt += "\n\n" + defaults
        if scope and scope.get("adjustments"):
            prompt += "\n\n用户已确认移出本阶段必验范围，保留原验证结果，不得记为通过。\n" + json.dumps(
                scope["adjustments"], ensure_ascii=False)
        if scope and scope.get("read_only"):
            prompt = (
                "本轮为用户追加的一次只读复核。以下模板中的直接修订要求不适用。"
                "只允许核对和记录证据，发现问题列出待办并返回 [TASK:review] 与 [NEXT_CMD]，不得修改文件。\n\n"
                + prompt
            )
        if as_json:
            _print_json(
                {
                    "domain": domain,
                    "slug": doc["slug"],
                    "code": doc.get("code") or "",
                    "project": doc["project"],
                    "phase": args.phase,
                    **({"scope": scope} if scope else {}),
                    "preferences": [p.to_dict() for p in prefs],
                    "prompt": prompt,
                }
            )
        else:
            print(prompt)
        return 0
