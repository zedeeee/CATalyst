# CATalyst 代码评审与优化执行清单 (Action Plan for Agents)

> 生成日期：2026-12-11  
> 适用范围：CATalyst 全仓（检索引擎、MCP Server、CLI、解析与构建管线、安装脚本、测试与数据资产）  
> 目标读者：接手修复与迭代的 Coding Agent。每条任务均包含**精确文件/行号、根因、修改规格、验收标准**。

---

## 0. 执行约束与防冲突指南（接手 Agent 必读）

1. **Ground Truth 铁律**：严禁凭记忆捏造 CATIA V5 COM 接口、方法、参数或枚举（见 `AGENTS.md`）。修改 `data/recipes/` 或 `data/pitfalls.json` 时，所有 API 签名必须经 `dist/catalyst.db` 或官方源码核验。
2. **BYOD 零真实库可测性**：任何改动必须保证在**无 `dist/catalyst.db` 与无 `dist/local/catalyst_docs.db`** 的 clean clone 环境下运行 `uv run --offline --extra dev pytest -q` 全量通过（0 failed，0 hang）。
3. **仓库卫生**：严禁提交 `data/raw/`、`dist/catalyst.db`、`dist/local/`、`*.chm` 或临时测试数据库。
4. **并行分域建议（防合并冲突）**：
   - **Track A（引擎与数据层）**：`src/engine/db.py`, `src/engine/docs_db.py`, `src/engine/object_graph.py`, `src/engine/synonyms.py`, `src/engine/text_utils.py`, `src/engine/pitfalls.py`, `src/engine/local_config.py`, `src/engine/linkage_builder.py`, `src/engine/caveat_miner.py`
   - **Track B（接口、渲染与数据资产）**：`src/mcp/server.py`, `catalyst_cli.py`, `src/engine/formatter.py`, `src/client.py`, `data/recipes/community_recipes.json`, `data/pitfalls.json`, `skills/`
   - **Track C（构建、解析与安装）**：`build.py`, `build_docs.py`, `install.py`, `install.ps1`, `install.sh`, `pyproject.toml`, `requirements.txt`, `src/parser/*`, `src/tools/linkage_diff_reporter.py`
   - **Track D（测试与文档）**：`tests/*`, `docs/*`, `README.md`, `README_CN.md`

---

## 1. P0 致命缺陷（优先止血，必须全部修复）

### P0-01：修复 FTS5 `bm25()` 权重与 `UNINDEXED` 列错位
- **位置**：
  - `src/engine/db.py:209-218, 947` (`usecases_fts`)
  - `src/engine/db.py:764-773, 860` (`comm_fts`)
  - `src/engine/db.py:229-241, 1322` (`apis_fts`)
- **根因**：SQLite FTS5 `bm25()` 权重按建表全列位置映射（含 `UNINDEXED` 列）。`usecases_fts` 第 0 列为 `id UNINDEXED`（共 7 列），但传了 6 个权重导致所有列权重左移一位（`title` 从 `10.0` 跌至 `2.0`，`workbench` 暴涨至 `8.0`）；`comm_fts` 第 0 列为 `idx UNINDEXED`（共 7 列），同样左移一位；`apis_fts` 共 10 列（末尾 2 列 `UNINDEXED`），仅传 8 个权重，结构脆弱。
- **修改规格**：
  - `usecases_fts`：`bm25(usecases_fts, 0.0, 6.0, 10.0, 2.0, 8.0, 4.0, 1.0)`
  - `comm_fts`：`bm25(comm_fts, 0.0, 10.0, 8.0, 6.0, 4.0, 2.0, 1.0)`
  - `apis_fts`：末尾显式补齐 `, 0.0, 0.0` 使参数数等于总列数 10。
- **验收**：单测构造两条仅 `title` vs `workbench` 命中差异的记录，验证 `title` 命中稳定排在 `workbench` 之前。

### P0-02：修复 SQLite `IN (...) COLLATE NOCASE` 语法错误
- **位置**：`src/engine/db.py:547` (`get_interface`)
- **根因**：`WHERE name IN ({placeholders}) COLLATE NOCASE` 将 `COLLATE NOCASE` 绑定到 `IN` 布尔结果而非左侧 `name` 列，大小写不一致的枚举名静默查空。
- **修改规格**：改为 `WHERE name COLLATE NOCASE IN ({placeholders})`。
- **验收**：单测在 `enums` 表插入 `CatPadType`，用小写参数类型 `catpadtype` 触发内联枚举查询，验证 `referenced_enums` 正确返回。

### P0-03：修复 `get_api_linkages` 路径归属判定恒假 Bug
- **位置**：`src/engine/docs_db.py:1156`（对照 `src/parser/docs_parser.py:947, 958`）
- **根因**：`base_root = doc_root_loc if "doc_samples" in rel_path or "online" in rel_path else install_root_loc`。但 `doc_samples` 存入 `rel_path` 的值为 `CAAScd.../samples/Foo.CATScript`（只有 `ref_id` / `sample_id` 带 `doc:` 前缀），导致全部官方文档样板错误拼到 `install_root_loc`。
- **修改规格**：以 `str(ref_id or "").startswith("doc:")`（或查 `doc_samples.source == 'doc'`）判断是否归属 `doc_root_loc`，其余回退 `install_root_loc`。
- **验收**：新增单测，在合成 `catalyst_docs.db` 中插入 `ref_id="doc:CAAScdMat/samples/importMaterialLibrary.CATScript"` 且 `rel_path="CAAScdMat/samples/importMaterialLibrary.CATScript"`，断言解析路径落在 `doc_root` 下而非 `install_root`。

### P0-04：清除社区配方库幻觉 API、错误签名与伪造代码
- **位置**：
  - `data/recipes/community_recipes.json:54-69`（Recipe #4：`measurable.GetPointsEnvelope` 幻觉方法，且 `source_url` 与 Recipe #1 雷同）
  - `data/recipes/community_recipes.json:71-86`（Recipe #5：`hs_factory.AddNewBoundary(1, ...)` 签名错误，应为 3 参或改用 `AddNewBoundaryOfSurface`）
  - `data/recipes/community_recipes.json:136, 187`（为过 `tests/test_recipes_schema.py:59` 硬塞 `_ = win32com.client.Dispatch`）
  - `tests/test_recipes_schema.py:59`
- **修改规格**：
  1. 重写或移除 Recipe #4（若保留包围盒配方，改用 CATIA V5 实际存在的 `SPAWorkbench` / `Measurable.GetAxisSystem` / `HybridShapeExtremum` 或移除）；修正 Recipe #5 为合法的 `AddNewBoundaryOfSurface(part.CreateReferenceFromObject(surface))`。
  2. 移除 Recipe #8 / Recipe #11 中的死代码 `_ = win32com.client.Dispatch`。
  3. 升级 `tests/test_recipes_schema.py`：允许纯批处理/决策型配方通过 schema（例如增加 `execution_mode` 或检查有效 Python 语法 AST 而不是硬搜 `"win32com"` 字符串），并在存在 `dist/catalyst.db` 时增加针对所有配方中调用的 COM 方法名的存在性门禁。
- **验收**：`pytest tests/test_recipes_schema.py` 通过，且全库不存在 `_ = win32com.client.Dispatch`、`GetPointsEnvelope` 或错误参数的 `AddNewBoundary`。

### P0-05：实现核心库、Docs Linkage 与 MCP 配置文件的全链路原子写入
- **位置**：
  - `src/parser/builder.py:40-59, 158-326` & `build.py:260-269`
  - `src/parser/docs_builder.py:177-226` & `build_docs.py:257-268`
  - `install.py:200-209, 225-268`
- **根因**：
  1. `CatalystBuilder` 直接 `unlink` / `DROP TABLE` 覆盖现网 `dist/catalyst.db`，异常或冒烟测试失败会毁掉原可用 DB；`build.py` 未关闭 `builder.conn`。
  2. `build_docs.py` 在 `os.replace` 生成正式 `catalyst_docs.db` 之后再跑 `LinkageBuilder` 原地删表并吞错；`CatalystDocsBuilder` 异常未清理 `catalyst_docs.building.db`。
  3. `install.py:register_mcp_config` 使用 `utf-8` 读（遇 Windows BOM 崩溃）、固定写单一 `.bak`（二次运行覆写原始备份）、直接 `write_text` 非原子写回、无条件继承旧 `existing_env` 导致旧 `CATALYST_DOC_ROOT`/`CATALYST_INSTALL_ROOT` 污染。
- **修改规格**：
  1. `CatalystBuilder` 改用 `catalyst.building.db` 临时库建库；显式 `close()`；`build.py` 先在临时库上跑 `run_smoke_test(tmp_db)`，全过后再 `os.replace(tmp_db, final_db)`（遇 `PermissionError` 走 `sqlite3.Connection.backup()` 并捕获 `OperationalError` 报错退出），`finally` 清理失败残留临时文件。
  2. `build_docs.py` 将 `LinkageBuilder(core_db_path, tmp_docs_db).build_linkages()` 前移到 `os.replace` 之前执行；失败时明确报错而非仅 `warning` 吞掉。
  3. `install.py:register_mcp_config`：用 `encoding="utf-8-sig"` 读；仅当目标文件已存在且内容变化时创建带时间戳的备份（如 `.bak.YYYYMMDDHHMMSS`，或在 `.bak` 不存在时保留首次 `.orig.bak`）；写入同目录临时文件后 `os.replace`；重建 `catalyst` 条目 `env` 时清除所有旧 `CATALYST_DOC_ROOT`/`CATALYST_INSTALL_ROOT` 再按本次参数写入。
- **验收**：在 `tests/test_installer.py` 与新增 `tests/test_builder_atomic.py` 中验证：建库中途抛异常不破坏原 DB；BOM JSON 配置可正常读写且不丢失其他 MCP Server；二次运行不覆盖首次备份；传 `doc_root=None` 会清除旧 `CATALYST_DOC_ROOT`。

### P0-06：消除多线程竞态、连接泄漏与只读库崩溃
- **位置**：
  - `src/mcp/server.py:45-48, 77-105, 787-788`
  - `src/engine/db.py:160, 168-178, 288-289, 744-794, 849-856, 1506-1520`
  - `src/engine/docs_db.py:271-294, 644-688, 1089-1097`
  - `src/engine/pitfalls.py:28-34, 60, 74`
- **根因**：
  1. `server.py` 单例懒加载无锁、无 FastMCP `lifespan` 关闭连接；`mcp.server.Server` 降级分支不可用。
  2. `CatalystDB._ensure_fts_indexes()` 无锁且吞错；`_search_community_recipes` 存在锁外持旧连接被热重载 `close()` 的 TOCTOU 崩溃；`CatalystDB.close()` 仅关当前线程连接，`CatalystDocsDB` 无 `close()`。
  3. `CatalystDocsDB._ensure_catnls_kind_and_accelerators()` 在只读库上执行 `ALTER TABLE` 直接崩溃；`get_api_linkages()` 自愈 `LinkageBuilder` 无锁且未传 `core_db_path`。
  4. `pitfalls.py` `stat()` 在锁外执行、文件删除后缓存不失效、空列表 `[]` 导致每次读盘、直接暴露内部可变 dict 引用。
- **修改规格**：
  1. 为 `get_db()` / `get_docs_db()`、`_ensure_fts_indexes()`、`_ensure_catnls_kind_and_accelerators()`、`get_api_linkages()` 自愈及 `_load_pitfalls_map()` 加上 `threading.Lock()`；在 `db.py` / `docs_db.py` 中维护线程连接注册集合并提供 `close_all()`，接入 FastMCP `lifespan`（同时删除无效的 `mcp.server.Server` 降级分支，或明确抛出带指引的 `ImportError`）。
  2. `_search_community_recipes` 全程在同一把锁内获取并执行或采用不可变快照 + 引用计数，不在另一线程执行期间关闭旧内存库。
  3. `CatalystDocsDB` 的自愈 `ALTER TABLE` / `LinkageBuilder` 捕获 `sqlite3.OperationalError`（如 `readonly database`）优雅降级；`LinkageBuilder` 显式透传 `core_db_path=resolve_db_path()`。
  4. `pitfalls.py` 锁内 `stat()`，以 `None` 区分未加载与空列表，对外返回浅拷贝或只读映射。
- **验收**：多线程并发调用 `get_db()`、`search_recipes()`、`get_api_linkages()` 无异常；将合成 `catalyst_docs.db` 设为只读后调用 `search_settings()` 与 `get_api_linkages()` 不崩溃。

### P0-07：修复正文清洗误杀、基类 Pitfall 漏报与 `linkage_diff_reporter.py` 死代码
- **位置**：
  - `src/engine/formatter.py:34, 51-52`
  - `src/engine/db.py:455`
  - `src/tools/linkage_diff_reporter.py:52-56, 77-89, 115-117, 128-129, 136-145`
- **修改规格**：
  1. `formatter.py:34`：将 `_INLINE_EXAMPLE_RE` 收窄为仅匹配 CHM 内联示例起头（如 `r"(?:^|\.\s+|\n)\s*Example\s*:.*$"` 或匹配 `Example\s+(?:This|The|Sub|Dim|Set)\b.*$`），严禁误截 `"for example ..."`。
  2. `db.py:455`：查 Pitfall 时按优先级同时查 `(canonical_name, m_name)` 与 `(declared_in, m_name)`（如存在基类规则自动继承命中）。
  3. `linkage_diff_reporter.py`：L52-53 改为 `row = cur.fetchone(); if not row or row[0] == 0:`；L115-117 改为真实 SQL `SELECT COUNT(*) FROM usecases / doc_samples / doc_pages`；L77-89 改为单条 `GROUP BY interface_name, target_type` 聚合查询消除 N+1；移除硬编码的 `"importMaterialLibrary.CATScript"` 与 `.capitalize()`，改为查真实 `interface_name` 原大小写与首个关联 `rel_path`；连接用 `with` / `try...finally` 关闭。
- **验收**：单测验证 `"Use this option, for example when exporting STEP."` 经 `sanitize_doc_text(..., strip_example=True)` 完整保留；在基类 `Document` 注册 Pitfall，查询子类 `PartDocument` 时命中；在合成库上运行 `generate_linkage_report()` 返回真实统计。

### P0-08：修复 CI / Clean Clone 下 `pytest` 挂起与失败
- **位置**：
  - `tests/test_installer.py:210-255` (`test_mcp_stdio_handshake_smoke`)
  - `tests/test_output_optimization.py:57-70, 293-295`
  - `tests/test_prefix_relocation.py:25-27`
- **根因**：
  1. `test_mcp_stdio_handshake_smoke` 无 `asyncio.wait_for(..., timeout=15)`，在沙箱/无真实 DB 环境下永久阻塞；且子进程启动 `src.mcp.server` 时需确保继承 `conftest.py` 的合成 `CATALYST_DB_PATH`。
  2. `test_output_optimization.py` 在无 `dist/catalyst.db` 时直接断言真实 CHM 的 `FirstLimit` 与长描述文案，直接 fail 2 条。
  3. `test_prefix_relocation.py` 合成 TOC XML 节点写成 `<Solution><Product>`，与 `parse_toc_xml` 要求的 `<ITEM searchFilter="Solution"><DITEM>` 不匹配。
- **修改规格**：
  1. 为 `test_mcp_stdio_handshake_smoke` 增加 `asyncio.wait_for(_probe(), timeout=20)`，并传入 `CATALYST_DB_PATH`（若真实库不存在则指向合成库或标 `@pytest.mark.real_db` / 复用 `conftest` 临时库），失败立即报错而非卡死。
  2. 在 `tests/conftest.py` 合成库中为 `Pad` 补齐 `FirstLimit` 属性、`SetDirection` 方法与完整的 `GetDirection` `description`/`returns_desc`（或将强依赖真实 CHM 文本的断言标为 `@pytest.mark.real_db`），确保无真实 DB 时 100% 通过。
  3. 修正 `tests/test_prefix_relocation.py` 的合成 TOC XML 为合法 `<ITEM searchFilter="Solution"><DITEM>` 结构并补充非空断言。
- **验收**：在无 `dist/catalyst.db` 环境下执行 `uv run --offline --extra dev pytest -q`，30 秒内全量完成且 `0 failed`。

---

## 2. P1 重要缺陷（功能对齐 / 检索精度 / 健壮性）

### P1-01：修复双语扩展被 `OR` 回退截胡 & 同义词构造互斥
- **位置**：
  - `src/engine/db.py:967-971, 1041-1044, 1062, 1363-1383, 1472`
  - `src/engine/docs_db.py:390-408, 710, 843-862, 948-960`
  - `src/engine/synonyms.py:118-135`
- **修改规格**：
  1. 检测 `contains_cjk(query)` 后，**优先**执行中→英概念扩展并跑 FTS5 `AND`，仅当严格查询与双语 `AND` 均无命中时才降级到 `OR`。
  2. `search_recipes` 当 `source="official"` 或 `source="community"` 时不提前绕过双语扩展逻辑。
  3. `synonyms.py`：若英文别名自身触发替换，不再同时把原词与同义词用 `AND` 绑在一起（避免 `"export step"` 生成 `"export step stp"`）；去重避免 `"Pad Pad"`。
  4. `docs_db.py:710`：`need_accelerators` 改为 `scope_norm == "accelerators" or (scope_norm == "all" and "+" in (query or ""))`。
  5. `docs_db.py:843-862`：`search_settings` 双语回退必须保留 `scope_clause`、`nls_file` 过滤与 `scope="headers"`，且先尝试 `AND` 再回退 `OR`。
  6. `docs_db.py:948-960`：`search_samples` 补齐 CamelCase 拆分、OR 回退与双语同义词扩展。
- **验收**：新增单测覆盖 `"导出 step"`、`"凸台 direction"`、`search_recipes("凸台", source="official")`、`search_settings("Ctrl", scope="accelerators")`、`search_samples("导出材质")`。

### P1-02：统一 CLI (`catalyst_cli.py`) 与 MCP (`server.py`) 行为与格式语义
- **位置**：`catalyst_cli.py:20-112, 149-260, 355-513`
- **根因**：CLI 仅 `get` 有 `--format` 且 `--format json` 调 `dump_compact_json`（与 MCP 语义相反）；大量重复渲染代码未走 `sanitize_doc_text()`、忽略 `terminal_pitfall`、缺 `docs_db` 关联和切片参数。
- **修改规格**：
  1. 删除 `catalyst_cli.py` 中重复的 `format_interface_markdown` / `format_enum_markdown` 及手写文本拼接，全部复用 `src/engine/formatter.py:format_mcp_output()`。
  2. 为所有查询子命令统一增加全局/公共选项 `--format {card,json,compact_json}`（支持读取 `CATALYST_OUTPUT_FORMAT` 环境变量，对齐 MCP 语义：`json`=pretty、`compact_json`=单行、`card`=精简卡片）。
  3. 补齐与 MCP 对称的标志：`usecase`/`recipe` 补 `--detail`/`--index`；`enum` 补 `--detail`；`doc-page` 补 `--view`/`--start-line`/`--end-line`/`--include-images`；`samples` 补 `--sample-id`/`--start-line`/`--end-line`/`--max-chars`；`get` 挂载 `docs_db.get_api_linkages`；`search` 挂载 `related_recipes`/`related_docs`。
  4. 清理 `server.py:486-487, 500-501` 与 `catalyst_cli.py:469-470` 的裸 `except Exception: pass`，改为 `logger.debug(...)`。
- **验收**：新增 `tests/test_cli.py` 对全部 12 个子命令做真实调用测试（含 `--format card` / `json` / `compact_json` 退出码与输出校验）。

### P1-03：补齐 MCP 工具参数边界校验、协议 `isError` 语义与 Token 防爆上限
- **位置**：
  - `src/mcp/server.py:60-61, 117-118, 174-178, 204-208, 255-256, 303-306, 347-348, 412-417, 450-455, 522, 628-630, 652-655`
  - `src/engine/db.py:572-593, 1234-1287`
  - `src/engine/formatter.py:73, 207-210, 309`
- **修改规格**：
  1. 抽取公共参数校验函数：钳位 `limit`（`1..50`）、`max_usecases`（`0..20`，`0` 明确表示不返回而非无限制）、`max_chars`（`>0`）、校验 `start_line <= end_line`；对 `source`/`detail`/`item_type`/`view` 做合法值校验，非法值返回清晰错误提示。
  2. `get_catia_usecases` / `search_catia_recipes` 传了 `index` 时，先按较大上限（或 `max(limit, max_requested_idx)`）取回再做 `slice_entries_by_index`，越界时提示有效范围 `1..N`。
  3. `get_catia_interface` 当 `include_usecases=False` 且 `max_usecases=0` 时，不强行输出过量 `Samples`/`Docs`（或提供独立开关/收敛上限）。
  4. `get_interfaces_by_member` 增加 `limit` 上限（默认如 `20`）并只返回匹配成员摘要，彻底杜绝搜 `"Name"`/`"Parent"` 引发数百 KB Token 爆炸。
  5. `formatter.py`：修复 L210（当显式传 `detail="full"` 时，无论 `member_filtered` 命中多少条，`is_lossless` 必须为 `True`）；修复 L207 `props` 为空时误判 `detail_mode`；L309 无损示例包裹 fenced code block；L73 `preserve_keys` 补齐 `"usecases"` 与 `"nls_entries"`；`get_catia_doc_page` 移除矛盾的 `output_format` 吞错回退；评估使用 FastMCP `CallToolResult(isError=True, ...)` 或抛出 `ToolError` 以确保协议层 `isError=True`。
  6. `db.py:572` 修复多成员逗号过滤 `member_name="A,B"` 只查 `member_patterns[0]` 的问题，以及 `"*"` 变 `LIKE '%%'` 的问题。
- **验收**：单测覆盖 `limit=-1`、`max_usecases=0`、非法 `detail="foo"`、`index="6"`、`member_name="*Fillet*", detail="full"`、`search_catia_api("Name")` 输出字节上限。

### P1-04：修复 `ObjectGraph` 寻路缺陷与 `pywin32` 调用提示错误
- **位置**：
  - `src/engine/object_graph.py:52-55, 109-136, 169-225`
  - `src/engine/db.py:118-135, 1131`
- **修改规格**：
  1. `object_graph.py`：Dijkstra 状态剪枝 `best_cost` 改为按 `(curr_low, hops)` 或支配关系判断，防止低代价超跳路径误杀短跳可行路径；统一 `subtype_cast` 在 `hops` 配额与输出中的计数；收紧 `Document`/`Factory` 向下转型边（禁止从具体子类 `PartDocument`/`ShapeFactory` 反向退化到基类再跳其他工作台子类）；修复 `Item(1)` 硬编码与 `db.py:1131` 终端签名富化不匹配的问题。
  2. `db.py:118-135`：区分 `io*`（`[in, out]`，既是入参又是出参，**不得**从 `in_params` 移除）与 `o*`（纯 `[out]`）；将 `[out, retval]` 占位变量名改为语义化名称（如 `result` 或类型名小写）而非误导性的 `f"{ret_clean.lower()}_status"`。
- **验收**：单测验证 `ShapeFactory -> HybridShapeFactory` 不会非法直跳；`io*` 参数同时出现在入参和返回值提示中；终端 `Item` 边正常富化签名。

### P1-05：修复安装脚本离线降级、解包器超时编码与解析器边界问题
- **位置**：
  - `install.ps1:85-97` & `install.sh:42-52`
  - `src/parser/chm_unpacker.py:19-26, 122-123, 166-173, 294-310`
  - `build.py:204-206, 278` & `build_docs.py:240-257` & `install.py:145, 479, 502`
  - `src/parser/html_parser.py:197-218, 232, 314, 377` & `src/parser/usecase_parser.py:27, 54-58`
  - `src/parser/inheritance.py:21-23, 50`
  - `src/parser/docs_parser.py:101, 127-140, 719-721, 900`
- **修改规格**：
  1. `install.ps1` / `install.sh`：`uv sync` 失败且降级使用已有 `.venv` 时，后续调用改为 `uv run --no-sync --offline python` 或直接调 `.venv` 内 `python`（保持 `install.ps1` 纯 ASCII）。
  2. `chm_unpacker.py`：所有 `subprocess.run(..., text=True)` 强制 `encoding="utf-8", errors="replace"` 并设置 `timeout`（如 `7z` 300s，`hh.exe` 180s）；校验退出码与关键文件 `jsTree.js` 存在性，而非仅判任意单 `.htm`；清空输出目录前增加安全哨兵校验防误删。
  3. `build.py`：锚定 `PROJECT_ROOT = Path(__file__).resolve().parent` 替换相对 `Path("data/raw")` / `Path("dist")`；`build.py` 与 `build_docs.py` 增加 UTF-8 stdio 配置；`subprocess.run(..., check=True)` 捕获 `CalledProcessError` 输出可读错误；修正 `build.py` 进度日志 `[1/8]..[8/8]`。
  4. `inheritance.py`：缺失 `jsTree.js` 时抛明确异常而非静默建无继承废库；L50 自环检测先判 `parent == class_id`。
  5. `html_parser.py` / `usecase_parser.py`：读取编码改为 `cp1252`（或按 `<meta charset>` 识别，fallback `cp1252`）；`"(read only)"` 改大小写不敏感；修复无括号 Property 返回类型提取；`usecase_parser.py` 锚点过滤集合改小写比较。
  6. `docs_parser.py`：支持 `.CATNls` 多行续行值；`normalize_install_root` 对齐支持 `intel_a`；L719-721 过滤 `/` 开头站内根图片路径；L900 检测 UTF-16 BOM（`\xff\xfe`/`\xfe\xff`）后用 `utf-16` 解码而非直接判二进制。
  7. `build_docs.py --modules`：改为增量更新现有库中对应 module 的行并局部重建 FTS/Linkage（或至少显式要求 `--overwrite` 防止误毁全量库）。
- **验收**：补充对应单测（含 `inheritance.py`、`usecase_parser.py`、`chm_unpacker.py` 超时与非零返回码、`.CATNls` 多行与 UTF-16 样本解析）。

### P1-06：修复 `docs_db.py` 空 JSON 崩溃、`LIKE` 未转义与 `local_config.py` 边界问题
- **位置**：
  - `src/engine/docs_db.py:412-413, 439, 481, 489-491, 573`
  - `src/engine/db.py:190, 645, 653, 1173, 1332`
  - `src/engine/local_config.py:89-104, 215, 223, 249-254`
- **修改规格**：
  1. `docs_db.py`：`json.loads(col or "[]") or []` 防止 JSON `"null"` 导致 `TypeError`。
  2. `_has_column` 对 `table_name` 加白名单正则校验；所有用户输入的 `LIKE` 参数使用公共 `_escape_like()` 配合 `ESCAPE '\\'`。
  3. `local_config.py`：`normalize_http_doc_root` 仅在路径不含 `/online` 时才追加 `/English/online`；`discover_from_catenv` 包裹 `OSError` 防止离线 SMB 断链崩溃。
- **验收**：单测验证 JSON `"null"` 列不崩溃、含 `%`/`_` 查询词不触发通配误匹配、深层 HTTP URL 不被错误追加后缀。

---

## 3. P2 架构重构与性能优化

### P2-01：补齐 SQLite `COLLATE NOCASE` 覆盖索引，消除全表扫描
- **位置**：`src/parser/builder.py:72-95, 311-312` & `src/parser/docs_builder.py`
- **修改规格**：
  - 为 `properties(interface_name COLLATE NOCASE)`、`properties(name COLLATE NOCASE)`、`methods(interface_name COLLATE NOCASE)`、`methods(name COLLATE NOCASE)`、`enums(name COLLATE NOCASE)`、`usecases(interface_name COLLATE NOCASE)` 建立索引；为 `properties`/`methods` 添加 `(interface_name, name)` 唯一约束防止重复解析累积脏行。
  - `usecases_fts` 改用 `content='usecases', content_rowid='id'` 外部内容表节省一半存储空间。
  - `builder.py:387` 读取 `data/recipes/*.json` 全部文件，与 `db.py:301` 及 `data/recipes/README.md` 保持一致。
  - 建库时 FTS5/Recipe 导入异常改为显式失败或强制非零退出（不再静默吞错）。
- **验收**：`EXPLAIN QUERY PLAN` 验证 `get_interface` 与 `get_interfaces_by_member` 全部命中 `SEARCH ... USING INDEX`（0 `SCAN`）。

### P2-02：抽取引擎底座并消除重复计算 / I/O
- **位置**：`src/engine/db.py`, `src/engine/docs_db.py`, `src/engine/text_utils.py`, `src/engine/local_config.py`
- **修改规格**：
  1. 抽取 `src/engine/sqlite_base.py`（`BaseSQLiteEngine`）：统一线程连接注册与 `close_all()`、`WAL`/`busy_timeout`、统一 FTS5 查询构建器（含布尔关键字剥离与特殊字符清洗）、`_has_column` 白名单。
  2. `db.py`：`get_interface` 去掉先 `COUNT(*)` 再 `SELECT *` 的重复查询；`get_usecases` 复用 `_comm_recipes_cache` 不再每次扫盘；`search_with_meta` / `search_recipes_with_meta` 改为单次取 `probe_limit` 切片或 `COUNT(*)`，不重跑整套检索。
  3. `docs_db.py` & `docs_builder.py`：建库阶段为 `doc_pages_fts`、`doc_samples_fts` 增加 `camel_tokens` 列并预计算 `sections_toc_json`；`get_doc_page` 延迟或可选控制图片/样本 `Path.exists()` 探测以规避 SMB 共享盘卡顿；`_extract_lead_summary` 跳过围栏代码块内 `#` 注释。
  4. `text_utils.py:9`：修复 `_CAMEL_LOWER_UPPER_RE` 避免将 `Factory2D`/`Get3DPoint` 错切为 `Factory2 D`/`Get3 D Point`（如仅切 `[a-z][A-Z]` 或保护 `[23]D`）。
  5. `local_config.py`：合并重复的 `resolve_doc_root*` 与 `resolve_install_root*` 公共骨架。

### P2-03：拆分 `formatter.py` 巨石文件 & 收敛 MCP Tool 参数别名
- **位置**：`src/engine/formatter.py`（970 行）、`src/mcp/server.py`
- **修改规格**：
  1. 将 `formatter.py` 拆分为 `src/engine/formatting/`（`sanitize.py`、`json_codec.py`、`api_cards.py`、`docs_cards.py`），原 `formatter.py` 保留兼容重导出。
  2. `formatter.py:287-291` 在 `detail="full"` 模式下渲染 `pitfall_warning.detail` 根因说明。
  3. 评估清理 `server.py` 7 个工具上 11 个冗余别名参数（或将旧别名标记 deprecated / 统一收敛），减少每轮 `tools/list` schema Token 消耗。

### P2-04：加速解析管线与增加 `core_meta` 版本可观测性
- **位置**：`src/parser/builder.py`, `src/parser/docs_builder.py`, `src/parser/docs_parser.py`, `src/engine/linkage_builder.py`
- **修改规格**：
  1. `builder.py`：合并 `CatiaHtmlParser` 与 `UsecaseParser` 为单次磁盘读取 + 单次 `BeautifulSoup` DOM 构建，并接入 `ProcessPoolExecutor`。
  2. `docs_builder.py`：通过 `ProcessPoolExecutor(initializer=..., initargs=(sample_lookup,))` 共享只读样本字典，避免 12,000+ 任务 tuple 重复 IPC 序列化。
  3. `linkage_builder.py`：L304/L326 改游标流式遍历避免 `fetchall()` 吃满内存；按 `declared_in` 聚合提升 Rule C 召回（同成员若唯一声明于同一基类则安全链接至 `declared_in`）；增加 VBScript `With ... End With` 作用域栈并按 `Sub`/`Function` 边界重置 `var_types`；收紧 `_CODE_LINE_HINT_RE` 降低英文说明误判。
  4. `catalyst.db` 新增 `core_meta` 表（`schema_version`、`catia_release`、`chm_sha256`、`built_at`、`parsed_files`、`skipped_files`）；`build_docs.py` 启动时比对 `core_meta.catia_release` 对跨版本混建发告警；`docs_parser.py` 统计并汇报跳过/解析失败文件数。

### P2-05：工程化打包与文档同步
- **位置**：`pyproject.toml`, `requirements.txt`, `src/mcp/server.py`, `README.md`, `README_CN.md`, `docs/architecture.md`, `docs/tutorial.md`, `skills/catalyst-query/*`
- **修改规格**：
  1. `pyproject.toml`：将 `pywin32>=306; sys_platform == 'win32'` 移入 `dependencies`；在 `src/mcp/server.py` 添加 `main()` 函数，并在 `[project.scripts]` 补齐 `catalyst-mcp`、`catalyst-build`、`catalyst-build-docs`；增加 `[tool.ruff]` 配置；移除或标明 `requirements.txt` 由 `uv export` 生成。
  2. 同步修正文档漂移：`docs/architecture.md` 表名改为 `docs_meta` / `doc_samples` / `doc_samples_fts`、修复第 4 节重复编号 `3.`；`README*.md` 项目结构将 `src/client/` 改为 `src/client.py` 并补充 `src/tools/`、`data/pitfalls.json`、说明 `CATALYST_PRETTY_JSON` 生效范围；`skills/catalyst-query/SKILL.md` 将 `python_mapping` 对齐 `card` 实际字段名。

---

## 4. 高价值新增功能点（按 ROI 排序）

### FEAT-01：精确抽取 IDL 参数方向（`in` / `out` / `inout`）
- **背景**：当前 `src/parser/html_parser.py:400-423` 未解析参数方向，`db.py:117-122` 仅靠首字母 `o`/`io` 盲猜，与 `AGENTS.md` 签名一致性要求冲突。
- **方案**：解析 CHM HTML 参数签名/描述中的方向标记并入库 `params_json`（新增 `"direction": "in" | "out" | "inout"` 字段），`db.py` 优先使用真实 `direction` 生成 `pywin32` 解包签名，仅对历史旧库回退首字母启发式。

### FEAT-02：离线防幻觉静态校验器 `verify_catia_script`（MCP Tool + CLI `check`）
- **背景**：项目已有 `LinkageBuilder` 类型传播引擎与 `catalyst.db` / `pitfalls.json`，但未产品化为代码提交前校验门禁。
- **方案**：新增 `src/engine/script_verifier.py`，对 Python (`ast`) / VBScript 代码离线校验：
  1. 接口/属性/方法存在性（拦截如 `GetPointsEnvelope` 幻觉 API）；
  2. 实参数量与必填入参/SafeArray 形态（拦截 `AddNewBoundary` 参数错误）；
  3. CATIA 高频反模式（`Item(0)` 1-based 越界、缺失 `ApplyWorkMode(DESIGN_MODE)`、需 `dynamic.Dispatch` 的 `CatalogDocument`/`DesignTable`）；
  4. `pitfalls.json` 规则匹配（如 `PutIcon` 传 `.jpg` 文件路径）。
  - 暴露为 MCP 工具 `verify_catia_script` 及 CLI `catalyst check <file>`，同时直接复用于 `tests/test_recipes_schema.py`。

### FEAT-03：MCP 实时会话诊断工具 `get_catia_session_info` + `CatiaClient` 现代化
- **背景**：`src/client.py` 吞掉 4 处异常、缺少 `CoInitialize()` 与 `dynamic.Dispatch` 辅助、未接入 MCP。
- **方案**：重构 `src/client.py`（支持线程 `CoInitialize`、`dynamic_dispatch(obj)` 封装、精确区分“未启动”与 `RPC_E_CALL_REJECTED`/模态弹窗阻塞、返回 Release/SP、ActiveDocument 类型与路径、Workbench ID、Selection 计数、`CATEnv` 与 `catalyst_docs.db` 版本对齐状态），暴露只读 MCP 工具 `get_catia_session_info`（非 Windows 平台优雅返回不可用说明）。

### FEAT-04：多跳接口链展开 `get_catia_interface_chain` & `ObjectGraph` 多态边增强
- **方案**：
  1. 在 `src/engine/object_graph.py` 补齐运行时多态转发边：`GetWorkbench("SPAWorkbench") -> SPAWorkbench`、`GetTechnologicalObject("Inertia") -> Inertia`、`Selection.Item(i).Value`、`Parameters -> RealParam/Length/Formula` 以及 `[out]` 参数对象返回边。
  2. 新增 MCP 工具 `get_catia_interface_chain(target, from_interface="Application")`，单次调用返回整条路径及沿途关键成员精简签名，将 4~5 轮 MCP 交互压为 1 轮。

### FEAT-05：`*SettingAtt` COM ↔ `Tools > Options` ↔ `.CATSettings` 双向桥接 + 中文 `CATNls` 映射
- **方案**：
  1. 在构建 `catalyst_docs.db` 时将 `*SettingAtt` COM 接口与 `CATNls` 面板及 `CATBatGenXMLSet` 仓库名关联；`search_catia_settings` 返回对应的 COM `SettingController` 名或明确提示走 `CATBatGenXMLSet/CATBatImpXMLSet` XML 往返。
  2. 可选索引安装目录下 `Simplified_Chinese/*.CATNls`，打通“中文界面菜单名 → 英文 Command Header / Setting Key”，并扩充 `src/engine/synonyms.py`（补齐拔模、抽壳、布尔、发布、阵列、镜像等高频工程词）与 `src/engine/search_grammar.py`（补齐 Knowledgeware / SheetMetal / DMU）。

### FEAT-06：企业私有配方挂载 & `Pitfalls` / `CaveatMiner` 自动化闭环
- **方案**：
  1. 支持 `CATALYST_EXTRA_RECIPES_DIR` 环境变量挂载团队私有配方目录（免污染开源仓）。
  2. 扩充 `data/pitfalls.json` 覆盖实战高频坑（`DisplayFileAlerts` 弹窗死锁、`Product.ApplyWorkMode(DESIGN_MODE)`、`dynamic.Dispatch` 绕过 `gen_py` 基类强转、`ExportData` 文件已存在报错、`Selection.Search` 界面语言依赖、`Part.InWorkObject` 前置、`Part.UpdateObject`、`VisPropertySet` 继承标志）。
  3. 改进 `src/engine/caveat_miner.py`（纳入 `properties` 描述、利用 `official_note`、收敛 `STRICT_PRECONDITION` 误报），接入建库管线生成 `method_caveats` 表并自动联动至 `get_interface`。

---

## 5. 建议测试与验收基线

每完成一个 Batch，接手 Agent 必须运行并确保通过：

```powershell
# 1. Clean Clone 合成库全量单测（无真实 DB 必须 0 failed、0 hang）
uv run --offline --extra dev pytest -q

# 2. 若本机存在 dist/catalyst.db 与 dist/local/catalyst_docs.db，额外执行真实库门禁与检索基准
uv run --offline --extra dev pytest -m real_db -q
uv run --offline --extra dev pytest tests/test_retrieval_benchmark.py -q
```

**扩展 `tests/golden_queries.json` 目标**：从当前 12 条扩充至 ≥ 40 条，覆盖 `search_api`、`search_recipes`（含中英混杂与 `source` 过滤）、`search_docs`、`search_settings`（含快捷键与中英查询）、`search_samples`、`object_graph` 多跳寻路、`pitfall_warning` 继承命中。
