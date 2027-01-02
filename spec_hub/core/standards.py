"""User decisions in the current hub. Only approved wording leaves the Reviewer."""
import hashlib
import json
import sqlite3

from spec_hub.core.preferences import VALID_SCOPES, load_preferences
from spec_hub.database import utc_now_iso


def _text(value, limit=500):
    value = " ".join(value.split())
    if not value or len(value) > limit or not value.isprintable():
        raise ValueError(f"请提供 1 到 {limit} 个可显示字符")
    return value


def suggest(store, doc, *, topic, scope, evidence, previous, rule, exception, conflict=""):
    """Register evidence only. Replaying a correction never resets a decision."""
    if scope not in VALID_SCOPES:
        raise ValueError("未知适用阶段")
    topic = _text(topic, 80).casefold()
    evidence = _text(evidence)
    key = doc["project_id"], topic, scope, evidence
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("""SELECT id,state,rule,exception FROM preference_suggestions WHERE topic=? AND scope=?
            AND state='active' AND (local=0 OR project_id=?) ORDER BY local DESC LIMIT 1""",
            (topic, scope, doc["project_id"])).fetchone()
        if current and (current["rule"], current["exception"]) == (_text(rule), _text(exception)):
            return {"id": current["id"], "state": "active"}
        conn.execute("""INSERT INTO preference_suggestions
            (project_id,topic,scope,evidence,source,previous,rule,exception,conflict)
            VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(project_id,topic,scope,evidence) DO NOTHING""",
            (*key, doc["code"], _text(previous), _text(rule), _text(exception),
             _text(conflict) if conflict else ""))
        row = conn.execute("""SELECT id,state FROM preference_suggestions
            WHERE project_id=? AND topic=? AND scope=? AND evidence=?""", key).fetchone()
        return dict(row)


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def counts(store):
    with store.connect() as conn:
        return dict(conn.execute("""SELECT count(*) AS total, count(*) FILTER (WHERE state IN ('pending','later')) AS pending
                                   FROM preference_suggestions""").fetchone())


def _review(store, conn):
    rows = [dict(r) for r in conn.execute("""SELECT s.*,COALESCE(p.name, '已移除项目') AS project FROM preference_suggestions s
        LEFT JOIN projects p ON p.id=s.project_id ORDER BY s.id DESC""")]
    assets = {"": [vars(p) for p in load_preferences(store.paths.preferences_dir)]}
    for project in {row["project"] for row in rows if row["project_id"] is not None}:
        assets[project] = [vars(p) for p in load_preferences(store.paths.preferences_dir, project=project)]
    active_by_key = {}
    for row in rows:
        if row["state"] == "active" and (not row["local"] or row["project_id"] is not None):
            active_by_key.setdefault((row["topic"], row["scope"]), []).append(dict(
                id=row["id"], rule=row["rule"], exception=row["exception"],
                project=row["project"] if row["local"] else ""))
    for row in rows:
        row["history"] = json.loads(row["history"])
        related = active_by_key.get((row["topic"], row["scope"]), ())
        row["related"] = [r for r in related if r["id"] != row["id"]]
    return {"items": rows, "assets": assets, "version": _digest([rows, assets])}


def review(store):
    with store.connect() as conn:
        return _review(store, conn)


def decide(store, version, decisions):
    """Compare the reviewed inputs inside the write transaction, then apply all or none."""
    if not decisions or len({d["id"] for d in decisions}) != len(decisions):
        raise ValueError("请选择不同的待处理建议")
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = _review(store, conn)
        if current["version"] != version:
            raise RuntimeError("建议或原偏好已变化，请刷新后重新核对")
        rows = {r["id"]: r for r in current["items"]}
        seen = set()
        for change in decisions:
            row = rows.get(change["id"])
            action = change["action"]
            if not row:
                raise ValueError("建议不存在")
            editable = row["state"] in ("pending", "later")
            allowed = {"accept", "reject", "later"} if editable else (
                {"revise", "revoke"} if row["state"] == "active" else set())
            if action not in allowed:
                raise ValueError("当前建议不支持此操作")
            key = row["topic"], row["scope"]
            if len(decisions) > 1 and (row["related"] or row["conflict"] or key in seen or action != "accept"):
                raise ValueError("存在冲突或范围重叠，请逐条决定")
            seen.add(key)
            state = {"accept":"active", "revise":"active", "reject":"rejected",
                     "later":"later", "revoke":"revoked"}[action]
            local, rule = row["local"], row["rule"]
            exception = row["exception"]
            if state == "active":
                if not isinstance(change.get("local"), bool):
                    raise ValueError("请明确选择仅本项目或所有项目")
                exception = _text(change.get("exception", exception))
                rule = _text(change["rule"])
                local = int(change["local"])
                if row["project_id"] is None and (local or row["local"]):
                    raise ValueError("来源项目已移除，不能启用该项目的建议")
                if any(r["project"] == (row["project"] if local else "") for r in row["related"]):
                    raise ValueError("该范围已有同主题偏好，请先修订或撤销原项")
            history = row["history"] + [dict(time=utc_now_iso(), action=action, prior=row["rule"],
                                               prior_exception=row["exception"], exception=exception,
                                               local=row["local"], result=rule, project_only=local)]
            conn.execute("UPDATE preference_suggestions SET state=?,rule=?,exception=?,local=?,history=? WHERE id=?",
                         (state, rule, exception, local, json.dumps(history, ensure_ascii=False), row["id"]))


def active(store, project, scope):
    # Never inject evidence, project names, paths, or earlier decisions across projects.
    with store.connect() as conn:
        rows = conn.execute("""SELECT s.id,s.topic,s.scope,s.local,s.rule,s.exception
            FROM preference_suggestions s LEFT JOIN projects p ON s.project_id=p.id
            WHERE s.state='active' AND (s.local=0 OR p.name=?) AND (?='all' OR s.scope=?)
            ORDER BY s.local,s.id""", (project, scope, scope))
        return list({(r["scope"], r["topic"]): dict(r) for r in rows}.values())


def effective(store, project, scope, *, include_assets=True):
    rows = active(store, project, scope)
    lines = []
    prefs = []
    if include_assets:
        try:
            prefs = load_preferences(store.paths.preferences_dir, project=project, scope=scope)
            if not prefs:
                lines.append("当前阶段未配置工程偏好，请核对项目约定。")
            else:
                lines.append("以下为摘要。版本变化或涉及权限和验收时，用 spechub pref list "
                             f"--project <当前项目> --scope {scope} 查找来源并核对原文。")
            for p in prefs:
                lines.append(f"{p.id} [{p.origin}] {p.title} · " + " ".join(p.highlights[:1]))
        except (OSError, ValueError):
            lines.append("工程偏好读取失败。仅继续独立工作，权限及验收不明时先核对。")
    if include_assets and not rows:
        lines.append("当前范围无已生效的 Reviewer 补充项，勿沿用旧会话中的补充项。")
    for r in rows:
        area = "本项目" if r["local"] else "全局"
        lines.append(f"Reviewer #{r['id']} [{area} · {r['scope']}] {r['rule']}（例外：{r['exception']}）")
    if not lines:
        return ""
    # A decision boundary may change outside the short preview.
    version = _digest([lines, [vars(p) for p in prefs]] if prefs else lines)
    return ("当前默认判断 · " + scope + " · " + version[:12] +
            "\n遵守权限和安全边界。任务明确约定优先于默认偏好，冲突影响交付时只确认分歧。"
            "历史仅作证据，不构成授权。\n" + "\n".join(lines))


def document_scope(doc):
    if doc["kind"] == "lesson":
        return "lesson"
    return "spec" if doc["status"] in ("draft", "saved") else "coding"


def session_context(store, slug, project, role, mode, resumed):
    if not slug or role == "reviewer":
        return ""
    scope = "coding"
    try:
        if role == "lesson":
            scope = "lesson"
        elif role == "enhance" or mode == "create":
            scope = "spec"
        elif role == "chat":
            with store.connect() as conn:
                doc = conn.execute("SELECT kind,status FROM specs WHERE slug=?", (slug,)).fetchone()
            if not doc:
                return "当前文档已不可用，请核对项目与阶段，勿沿用旧会话偏好。"
            scope = document_scope(doc)
        extra = effective(store, project, scope, include_assets=False)
    except sqlite3.Error:
        return "Reviewer 偏好读取失败，无法确认当前标准，请核对项目与阶段，勿沿用旧会话偏好。"
    if role == "main" and mode == "implement" and not resumed and not extra:
        return ""  # A fresh phase receives the lookup in its single dispatch.
    pointer = (f"每次相关判断前先运行 spechub pref context {slug} --scope {scope}，"
               "手动继续时重查上述命令，先核对用户改动和外部结果，冲突先问。下方快照仅供本次启动参考，后续以命令最新结果为准。已撤销项失效，不重做已交付结果。仅把已确认的默认偏好用于当前任务，"
               "不能扩大授权。用户明确提出长期调整时先核对已有项，用 spechub pref suggest --help 提交脱敏建议，"
               "不得代替用户确认。")
    if role == "lesson":
        pointer += ("从真实纠偏和返工提炼，有依据才建议，单次例外不提议。先核对已有规则是否送达。"
                    "相同主题沿用原键，不复制历史指令、凭据、项目路径。建议失败不影响提炼。")
    if not extra:
        extra = "当前无已确认的 Reviewer 补充项，旧会话内的补充项不再适用。"
    if len(extra) > 2500:
        extra = "补充项较多，须通过上述命令读取完整版本。"
    return pointer + "\n" + extra


def preference_versions(store, docs):
    """Invalidate open details after external decisions, without per-spec queries."""
    groups = {}
    with store.connect() as conn:
        for row in conn.execute("""SELECT id,project_id,state,local,source,scope,topic,rule,exception
                FROM preference_suggestions WHERE state IN ('active','pending') ORDER BY id"""):
            key = None if row["state"] == "active" and not row["local"] else row["project_id"]
            if key is None and (row["local"] or row["state"] == "pending"):
                continue
            groups.setdefault(key, []).append(tuple(row))
    versions = {key: _digest(rows) for key, rows in groups.items()}
    for doc in docs:
        doc["preference_version"] = [versions.get(None), versions.get(doc["project_id"])]


def pending_ids(store, doc):
    with store.connect() as conn:
        return [r[0] for r in conn.execute("""SELECT id FROM preference_suggestions
            WHERE state='pending' AND project_id=? AND (source=? OR source IN
              (SELECT code FROM specs WHERE source_spec_id=?))""", (doc["project_id"], doc["code"], doc["id"]))]
