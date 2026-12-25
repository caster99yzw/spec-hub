---
id: pref-test-verify
title: 测试与验证分层
scope: spec, coding
default_severity: important
---

## 规范

1. `tests/` 与 `verify/` 严格分界：
   - **常规单测（`tests/`）**：统一使用 Python 标准库 `unittest`（`unittest.TestCase` + `tempfile.TemporaryDirectory` + `unittest.mock`，严禁引入 `pytest`），要求快速、纯逻辑、无副作用、自包含；**禁止在常规单测中拉起真实 `git` 子进程、真实浏览器或重型外部服务**，优先复用内存/fake 替身（如 `tests/fakes.py`），临时产物全部落在临时目录并可靠清理（Windows 下注意显式关闭 SQLite 句柄、统一 `Path.resolve()`）。
   - **真实重度验证（`verify/`）**：涉及真实进程、端到端 UI、跨仓联调或评测的场景归入 `verify/`，坚持 **Benchmark First**（先确立可复现基线再改方案），所有结论必须附带真实运行输出证据。

2. 三段式 Verify 验收准则：
   - **是否补充了对应回归用例**：新增能力或修复 Bug 后，是否补齐了覆盖该路径的单测 / Verify 用例；
   - **是否全绿**：运行完整相关测试集并给出真实命令与退出码/通过数，禁止只跑单个 happy-path 或口头宣称“应该没问题”；
   - **核心指标/行为不退化**：既有能力、关键性能与边界行为无回归，禁止通过改评测标准、删断言或放宽阈值换取假绿。

3. 可判定违例清单（命中以下任一条默认判 `important`）：
   - **测试框架不统一**：新增或修改的 Python 单测引入 `pytest`（`import pytest` / `tmp_path` / `monkeypatch`）或其他第三方测试框架；
   - **慢/重外部依赖或环境污染**：常规单测直接拉起真实 `git` 子进程、写入仓库真实目录未清理、泄漏文件/DB 句柄或污染 `os.environ`；
   - **假绿、放水与改评测标准**：无理删除有效回归、放宽断言、只做 `result is not None` / `exit_code == 0` 走过场弱断言，或修改既有评测基准/预期文件以掩盖失败；
   - **Flaky 反模式**：硬编码 `time.sleep` 赌并发时序、`try/except` 吞掉断言异常、或盲目重试掩盖不稳定；
   - **无真实证据**：未实际运行测试/命令就宣称通过，或用“静态看代码应该没问题”代替执行结果。

## 反问句清单

- 这次改动是否补了对应单测/Verify？全量单测命令实际跑了吗、全绿吗？
- 有没有在常规单测里拉起真实 `git`/外部进程，或者留下未清理的临时文件与句柄？
- 断言是否真正校验了核心业务状态与边界，还是走过场的弱断言/放水改标准？
