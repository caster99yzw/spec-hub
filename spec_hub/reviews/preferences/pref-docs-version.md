---
id: pref-docs-version
title: 文档与版本纪律
scope: spec, coding, lesson
default_severity: important
---

## 规范

1. 严守各类文档角色边界，禁止塞入无关内容：
   - **`README.md`**：只写当前定位、目录职责、最小上手/验证命令、核心公开契约与已知限制；**严禁塞入开发过程流水账、版本更新历史（Changelog）、任务 TODO 或长篇复盘**；
   - **代码注释与 `docstring`**：只写公开契约、“为什么”、易错边界与安全/隔离约束；严禁逐行翻译代码或写修改日记；
   - **报错文案与 CLI help**：准确指向当前真实参数、配置键与路径，不残留旧名；
   - **LESSON 文档**：只沉淀可复用的触发场景、硬红线与避坑教训，严禁复述 Spec 原文或凑字数流水账。

2. SemVer 版本号与交付纪律：
   - **SemVer 同步维护**：对外能力变更、重要修复或每次正式提交前按项目约定同步维护 SemVer 版本号（如 `spec_hub/__init__.py`、`pyproject.toml`）；前端静态资源（`app.js` / `style.css`）改动必须同步递增 `index.html` 的 `?v=` 缓存版本号；
   - **提交边界（L2）**：阶段内开发与 Review 严禁自动执行 `git commit`、`git push` 或调用提交类 skill，必须等人工 review 后再由用户发起；提交说明需简洁可读、忠实概括本次改动。

3. 可判定违例清单（命中以下任一条默认判 `important`）：
   - **事实矛盾或过时声明**：`README.md`、CLI help 或报错文案与最新源码（命令、参数、路径、默认行为）矛盾，或遗漏本次新增的核心公开入口；
   - **文档角色越界**：在 `README.md` 堆砌版本历史/过程流水账，在文档或示例中写死个人绝对路径/真实凭据，或在 `LESSON` 里大段复述 Spec 原文；
   - **静态缓存或版本脱节**：改动前端静态资源未递增 `?v=`，或阶段交付擅自执行 `git commit` / `git push`。

## 反问句清单

- 本次新增或修改的 CLI、API、路径、默认行为，`README.md` 与 CLI help 是否已同步且无矛盾？
- `README.md` 里有没有混入版本历史或过程流水账？`LESSON` 里有没有废话凑字数或复述 Spec？
- 如果改了前端 `app.js` / `style.css`，`index.html` 里的 `?v=` 递增了吗？
