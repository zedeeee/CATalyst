# `StartCommand` 命令 ID 检索事故复盘与改进建议

> 案例：中文菜单「组建为新集合」→ 需要的 `CATIA.StartCommand` 命令 ID。
> 结论：不是模型推理失误，而是工具输出了**「唯一但错误」**的答案——错误项被高亮，正确项被分类器掩埋。
>
> 数据基线：CATIA V5R27 SP6（B27），`dist/local/catalyst_docs.db`，`built_at=2026-12-12`，
> `catnls_entries` 387,574 条（header 118,612 / option 123,756 / ui 144,777 / accelerator 429）。

## 1. 问题是什么

正确答案是 `AsmCstSetGroup`；工具侧给出的候选是 `CATCmdGroupInCstSet`，实测 `StartCommand` 报「未知命令」。

四个缺陷，前三个是数据分类缺陷，第四个是接口设计缺陷：

| # | 缺陷 | 代码位置 | 实测影响 |
| --- | --- | --- | --- |
| A | `.UndoTitle` 被规则判定为命令头 | `src/engine/docs_db.py:823-830` 的 `%.undotitle` 分支 | 9,378 行被误标为 `header`。命令**实现类**的撤销栈标签被当成了命令头 |
| B | 命令头 ID 提取写死为 `nls_key.split(".")[0]` | `src/engine/docs_db.py:135-137` | 该规则只对两段键成立。31,801 个三段 `.Title` 中有 13,195 行首段=文件名，取到的是文件名而非中间段 |
| C | 文件级 `is_option_file` 标记 + 正则范围过宽 | `src/parser/docs_parser.py:185-187` 的 `_OPTION_FILE_RE` 含 `Assembly/Part/Drafting/Catalog` | `CATAssembly.CATNls` **整文件**被判为 option，其中 118 个命令段落全部从 `scope=headers` 消失。同时 `docs_parser.py:1085` 把 `.ShortHelp`/`.LongHelp` 行强制标为 option，直接破坏「Title+ShortHelp+Help 三件套」判据 |
| D | `include_catnls` 触发条件过窄 | `src/mcp/server.py:651`，`" " not in search_query and len >= 3` | 自然语言菜单文本必含空格，永远不会走 CATNls 路径，只返回一句无关 hint |

A + C 叠加构成本次事故的完整形态：

1. `search_catia_settings(scope="headers")` 搜「组建为新集合」→ 仅命中 `CATCmdGroupInCstSet.UndoTitle`，**唯一且错误**；
2. 正确项 `CATAssembly.AsmCstSetGroup.Title / ShortHelp / Help` 三条全被标为 `option`，在 headers scope 下不可见；
3. 工具进一步把 A 的结果格式化为 `GUI Command Header: catia.StartCommand('CATCmdGroupInCstSet')`（`src/engine/docs_db.py:135-137`），这是一句可直接粘贴执行的错误代码，而非「候选」。

还有一层更隐蔽的问题：复盘过程中把源码里 `split(".")[0]` 的写法当作佐证结论的第三条证据——**用实现反证规范，形成循环论证**。同理，`.CATRsc` 里没有 `GroupInCstSet` 也被当作负证据，但全库只有 86/2963 个 CATRsc 文件含 `.Accelerator`（共 472 个键），在这个数据密度下「查不到快捷键」几乎不携带信息。

## 2. 如何解决的

实际排查路径是正确的，值得逆向固化为规则：

| 信号 | 内容 | 强度 |
| --- | --- | --- |
| Accelerator 兄弟键 | `CATAssembly.CATRsc` 含 `CATAssembly.AsmCstSetGroup.Accelerator="Ctrl+W"`（已在磁盘核实） | 强（正向） |
| 三件套齐全 | 同一命令段落下 `Title / ShortHelp / Help` 全有；全库 9,394 个段落满足，`AsmCstSetGroup` 在其中，`CATCmdGroupInCstSet` 只有 `UndoTitle` | 强 |
| 命名前缀 | `CATCmd*` 是实现类（全库 21 个），`CATCmdGroupInCstSet` 正是 `UndoTitle` 的宿主 | 中 |
| 键段数 | 两段 → 文件名即 ID；三段 → 中间段才是 ID | 强（判定规则） |

连接层是另一个独立问题：本机存在两个 CNEXT 实例，`GetActiveObject` 只能拿到旧实例，需按 PID 定位 STA 主线程并封送 `IDispatch`（Bifrost），才连上目标实例。

最后的验证闭环：在 Assembly Design 工作台选中 3 个约束，发送 `StartCommand("AsmCstSetGroup")` 后选择集 3 → 0，命令被正常消费。至此才算完成，静态推断不能算完成。

## 3. 参考建议

### 3.1 分类粒度从「行 / 文件」改为「命令段落 `(file_stem, cmd_seg)`」

段落才是自然判定单元：单个 CATNls 文件可承载上百个命令段（`CATAssembly` 有 118 个），任何文件级 `is_option_file` 判定都必然出错。

- 两段键 `stem.Title` → `cmd_id = stem`，`kind = header`
- 三段键 `stem.X.Title` → `cmd_id = X`，`kind = header`
- 段落内 `Title + ShortHelp + Help` 齐全 → header 强信号（9,394 段）
- 段落存在 `.Accelerator`（由 CATRsc 注入）→ 加分项，不作必要条件（全库仅 472 键）
- `.UndoTitle` → 新增 `kind = 'undo'`（9,378 行），**不得进入 headers，不得产出 StartCommand 片段**
- `file_stem` 前缀 `CATCmd*` / `CATDlg*` → 实现类，减分
- `file_stem` 命中 `_OPTION_FILE_RE` 不再整文件强制 option，降级为弱先验；`Assembly/Part/Drafting/Catalog` 这几个产品名必须移出或显著降权

### 3.2 修正 ID 提取并停止输出伪精确代码

`_resolve_setting_bridge` 按键段数决定 ID，并附带置信度与依据；只有「三件套齐全」或「Accelerator 命中」级别的强信号才输出可执行片段，否则输出 `candidate`。本次事故的直接成本就是一句语气确定的错误代码。

### 3.3 结果必须携带证据与覆盖率

每条命中带 `evidence`（例：`["CATAssembly.CATRsc 有 Accelerator Ctrl+W", "Title+ShortHelp+Help 齐全"]`），并返回 `scope_coverage`（如 accelerator 索引仅覆盖 86/2963 文件）。复盘的核心教训是「agent 无法区分『没有』和『没索引』」，这只能由工具侧声明解决。

### 3.4 放宽 `include_catnls`，改为路由而非兜底

去掉 `" " not in query` 限制；对含中文、多词、菜单式短语的查询，主动做 COM + CATNls 双路检索并返回 `route_hint`。当前「仅在 0 COM 命中时兜底」等价于「含空格的查询永不触发」。

### 3.5 增加「菜单文本 → 命令 ID」单入口工具

`resolve_catia_command("组建为新集合")` 一次返回 top-3 候选 + 每项证据 + 建议的 `StartCommand` + 依赖前置条件（工作台、是否需要 CSO 预选）。当前流程要求 agent 自己走 5 步、跨 3 个工具，任何一步的工具缺陷都会放大为错误结论。

### 3.6 实测结果回流

新增 `verified_commands` 表：`cmd_id / workbench / cso_requirement / verified_at / source=live_session`。本次 `AsmCstSetGroup` 已实测通过（Assembly Design，需先选中约束），这类事实应固化，而不是每次重新推理。

### 3.7 回归测试

`tests/test_scoped_search.py:73-85` 只覆盖 `OpenInNewWnd` 这类顺畅正例，需补本次事故的双向用例：

- `search_catia_settings(query="组建为新集合", scope="headers")` 必须返回 `AsmCstSetGroup`；
- `CATCmdGroupInCstSet` 不得出现在 `scope="headers"`，且其 `automation_bridge` 不得包含 `StartCommand`。

### 3.8 文档与规则补充

`skills/catalyst-query/SKILL.md:23` 已写明命令 ID 用 `scope=headers`，但缺少禁止清单，建议补：

- 不要直接全目录 grep `msgcatalog`（必须 `--include="*.CATRsc"`，否则超时）；
- 不要把 `UndoTitle` 当命令头；
- 不要用 `search_catia_api` 找命令 ID（`include_catnls` 触发条件不适用）。

## 4. 改进方向（按优先级）

| 优先级 | 方向 | 内容 | 目标 |
| --- | --- | --- | --- |
| P0 | 正确性 | `UndoTitle` 降级为 `undo`；ID 提取按键段数；`_OPTION_FILE_RE` 移除 `Assembly/Part/Drafting/Catalog` | 消除「唯一但错误」的输出 |
| P1 | 召回与路由 | 段落级 `entry_kind` 重建（一次性 migration + 增量自愈）；放宽 `include_catnls` 触发；输出补 `evidence` 与 `scope_coverage` | 让正确答案不再被文件级标记掩埋 |
| P2 | 闭环 | `verified_commands` 表 + 实测回流；结果携带工作台 / CSO 前置条件 | 补上「证据链充分但未实测」的缺口 |
| P3 | 体验收敛 | 「中文菜单文本 → 命令 ID」收敛为单入口工具 | 减少 agent 自发推理步数，降低绕开工具直查 SQLite 的概率 |

一句话总结：根因不在推理，而在**分类器的三条错误规则（`.UndoTitle`→header、`split('.')[0]`、`Assembly`→option）恰好同时作用于同一个案例，且工具以确定性语气输出**。修这三条成本很低，收益是消灭最容易被信任的一类错误。

## 附录：数据复核

```python
# 只读方式打开构建产物，避免触发 -wal/-journal 写入
import sqlite3
c = sqlite3.connect("file:C:/Users/hyl/git/CATalyst/dist/local/catalyst_docs.db?mode=ro&immutable=1", uri=True)
cur = c.cursor()

cur.execute("select entry_kind, count(*) from catnls_entries group by 1").fetchall()
# [('ui',144777), ('option',123756), ('header',118612), ('accelerator',429)]

cur.execute(
    "select count(*) from catnls_entries where entry_kind='header' "
    "and lower(nls_key) like '%.undotitle'"
).fetchone()
# 9378  -> 缺陷 A 的规模

cur.execute(
    "select file_stem, nls_key, entry_kind, is_option_file from catnls_entries "
    "where nls_key like '%AsmCstSetGroup%' limit 12"
).fetchall()
# [('CATAssembly','CATAssembly.AsmCstSetGroup.Title','option',1),
#  ('CATAssembly','CATAssembly.AsmCstSetGroup.ShortHelp','option',1),
#  ('CATAssembly','CATAssembly.AsmCstSetGroup.Help','option',1),
#  ('CATAssembly','CATAssembly.AsmCstSetGroup.Accelerator','accelerator',0)]  -> 缺陷 C 的直接证据
```

关键计数：

- `.Title` 两段键 23,313 行 / 三段键 31,801 行，其中 13,195 行「首段=文件名且中间段≠文件名」→ 按 `split('.')[0]` 必然取错；
- 三段命令段落共 34,925 个，含 `.Title` 的 20,543 个，三件套齐全的 9,394 个；
- 两段 `.Title` 覆盖 3,554 个文件（文件名即命令 ID 的候选）；
- `.CATRsc` 实际含 `.Accelerator` 的文件仅 86/2963、键 472 个，因此「无快捷键」不能作为否定证据。
