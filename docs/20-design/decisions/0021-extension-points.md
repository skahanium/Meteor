# ADR-0021：扩展点——hooks、skills 与 MCP 的边界与失败语义

> 状态：已定稿（M6-13 收尾定稿）
> **hooks 一节已在 M6-6（契约与三个点）与 M6-7（装载、配置与故障注入矩阵）落地**
> （`src/meteor/hooks/` + `src/meteor/app/hooks_wiring.py`）；
> **skills 一节已在 M6-8 落地**（`src/meteor/skills/` + `src/meteor/tools/skill.py` +
> `src/meteor/app/skills_wiring.py`）、**MCP 一节已在 M6-11（客户端内核与 stdio 传输）
> 与 M6-12（工具适配与权限门）落地**（`src/meteor/mcp/` + `src/meteor/app/mcp_wiring.py`）。
> 下面写的是实现后的样子。
> 日期：2026-12-26

## 背景

M6 要给 Meteor 加三个扩展点：生命周期钩子、按需加载的技能、外部工具服务器（MCP）。
三件事看起来无关，但它们是同一个问题的三个面：**框架留了口子让别人往里加东西，
而每加一个口子，就多一条绕过框架自己定的规矩的路**。

现有约束已经把路框住了：

- ADR-0006 要求**判定必须在 harness 进程内**，不通过子进程、网络或插件机制；
  `boundary.md` 记着实测——4 个用子进程跑判定钩子的生产 harness 在钩子崩溃后
  **60/60 全部放行**，2 个进程内的全部拒绝（0/30）；
- `decoupling.md` 第 3 条"不做插件运行时 / 动态加载"、第 6 条"工具不做动态发现 /
  能力协商"；第 4 条"不做通用事件总线——钩子只在明确的几个点"；
- 原则 5：所有外部通信走一个门（架构守卫只允许 `model/` 与 `testing/` `import httpx`）；
- `ADR-0018:119`：硬编码会让 L2 自造工具与 MCP 工具无路可走——它们必须能声明 `ToolAccess`。

## 考虑过的方案

1. **往循环里加 `if`**：配了钩子就调、配了技能就拼、配了 MCP 就换执行路径。
   问题：`loop.py` 只剩 13 行余量（287/300）；
   每条新路都要重新记得做权限判定，漏一条就是漏洞。
2. **做成插件运行时**（动态加载第三方代码）。问题：与"代码可控"和边界直接冲突——
   模型能加载代码就等于没有边界（`vision.md` 已列为不做）。
3. **扩展点只提供"加严"能力，契约放在最底层**（本 ADR 的选择）。

## 决定

选方案 3。

**hooks**

- **位置**：`hooks/` 独立目录，契约只依赖 `types` / `cancel`，被 `agent/` 与 `tools/` 依赖
  （与 `permission/` 同款位置——`tools/` 不能依赖 `agent/`）；
- **三个点**：`before_request`（装配后）、`permission`（工具管道第 4 步判定之后）、
  `after_turn`（记账后），对齐 `loop.svg` 画的三处（`overview.md` 曾写"四个钩子点"，
  M6-6 已修正为三个；`loop.svg` 也已从"预留"改成"已落地"）；
- **两类**：观察型（失败只记日志）与闸门型；
- **闸门型只能加严**：只有"拒绝"一种能力（allow → deny），**不能放宽**，
  也不能把 allow 改成 ask（要 ask 请写权限规则）；
- **一律进程内**，不做 shell 钩子；配置里不接受命令入口；
- **失效即拒绝**：异常 / 超时（默认 5 秒，**拍的，待实测调整**）/ 返回格式错误
  → 拒绝该次操作、会话继续、记 `HookEvent`；观察型失效只记日志；
- **决策不进上下文投影**，只进日志事件；恢复 / 分叉**不重放**钩子。

M6-6 实现时定下的几条细节（施工单没写、实现时必须选）：

- **`after_turn` 只允许观察型**：那个点上没有可拒绝的操作，闸门型注册进去只会"看起来在保护"，
  所以注册时直接报错，不让它静默变成空操作；
- **`before_request` 是每个模型请求一次**，不是每轮一次（一轮多步会触发多次）；
  被闸门型拒绝时记一条 `HarnessMessageEvent`、以 `finish_reason="hook_denied"` 收尾，
  模型**一次都不调用**；
- **同一个点上的所有钩子都会跑**，即使前一个已经拒绝——多记一条结论比少记一条有用；
- **观察型返回 `deny_reason` 不拒绝**：如实记成 `pass` 并写明"已忽略"，
  否则钩子作者会以为它在拦；
- **一条局限**：异常收尾的 turn（未捕获异常走 `abort_unfinished_turn`）不触发 `after_turn`，
  因为那条路径是同步兜底；正常 / 取消 / 预算触顶三条路径都会触发。

M6-7 装载时定下的几条细节（同样必须选）：

- **配置**：`config.toml` 的 `[[hooks]]` 表数组——`name` / `point` / `kind` /
  `entry`（`包.模块:属性`）/ 可选 `timeout`（缺省用注册表的 5 秒）。**结构错误在启动时
  报错**（退出码 2、点名是哪个钩子），不跳过、不默认放行——一个装不上的闸门型钩子如果被
  "容错"掉，用户会以为它在拦；
- **入口三种形态**：函数 `fn(payload, cancel)`、带 `run()` 的实例、无参构造的类。
  `name` / `point` / `kind` **一律由配置说了算**——入口只负责"跑"；
- **两条硬约束都在装载时做，且都先于导入**：配置文件必须在工作区之外
  （`--config` 指定的文件同样过这一关，先 `resolve()` 再比较，防符号链接逃逸）；
  **入口模块也必须在工作区之外**——钩子是在 harness 进程里跑的任意 Python 代码，
  入口落在工作区内等于给模型一条"写文件 → 进程内代码执行"的提权通道。
  后者用 `importlib.util.find_spec` 定位（**只定位、不执行**），所以拒绝发生在导入之前；
- **钩子跑在守护线程里**：`asyncio.wait_for` 拦不住纯 CPU 死循环（协程霸占事件循环时
  没有任何计时器能触发），所以每个钩子在自己的线程里跑（协程钩子在线程里另起事件循环），
  主循环只 `wait_for` 那个 future。**代价**：超时之后钩子线程仍在跑——线程杀不掉，
  只能保证它不阻塞会话；用守护线程而不是 `asyncio.to_thread`，正是为了进程退出不被卡住
  （默认执行器在 `asyncio.run` 收尾时会 join）；
- **装载期与运行期语义不同**：装载期失败 = 报错退出；运行期失败 = 失效即拒绝 / 只记日志，
  会话继续。两个阶段都是"失效即拒绝"，只是一个拒绝启动、一个拒绝操作；
- **可见性**：启动横幅列出装了哪些钩子、挂在哪个点、是观察型还是闸门型；
  `meteor --list-hooks` 给同一份事实的纯文本版。

**skills**（M6-8 已落地）

- 技能是**说明书，不是代码**；是**不可信数据**，能提供任务参数、不能决定授权范围；
- **目录必须在工作区之外**（与 `permission/rules.py` 的规则文件同款校验），
  **每次 `load_skill` 再校验一次**（目录可能被换成符号链接），目录权限 `0o700`
  ——已存在但权限更宽则**拒绝装载**（不悄悄改别人的权限位）；
- **路由**：系统提示的一个 `SystemSection` 只放"名字 + 一句话"；
  **全文按需加载**（`load_skill` 工具返回，作为 tool result，可被 M4 标记 / 清扫）；
- **格式要求**：技能必须含"怎么验证做对了"一节，缺则装载报错。
  依据是外部调研结论（最有效的改进是扩大技能里的验证范围）——
  **效果待真实后端验证**，不写成"实验证明有效"。

M6-8 落地时定下的几条细节（施工单写"作为边界内只读 `extra_roots` 接入"，实现时必须改）：

- **技能目录是判定器上的新字段 `readonly_roots`，不是 `extra_roots`**：
  `extra_roots` 会进沙箱的可写根，等于把技能目录交给 `bash` 写。
  `readonly_roots` 的语义是**边界内可读、写与"申请授权去写"一律 deny**，
  且**所有档位**下都 deny（`danger-full-access` 也拦，规则 allow 与人批准都救不回来），
  并且**不**进沙箱可写根。判定的这一步放在宪法层之后、档位与规则之前；
- **`load_skill` 声明 `ToolAccess(action="read")`，刻意不声明 `path_args=("name",)`**：
  判定器会把声明的路径参数按**工作区**解析，技能名会变成 `<工作区>/<name>`——
  落在边界外，每加载一次都要人点头，"边界内零打扰"就破了。
  名字到路径的收敛由工具自己做（拒绝分隔符 / `..` / 绝对路径）；
- **技能不可写是三层**：工具名收敛 → 判定器只读根 → 沙箱（技能目录不是可写根）。
  **第三层只在第 2 级生效**：没有操作系统沙箱时 `bash` 的自由文本命令判定不了，
  写技能目录拦不住（见局限）；
- **格式**：`---` 元信息头（`summary` 必填——索引靠它路由；`name` 可选但必须与文件名一致）
  + 正文 + `## 怎么验证做对了`（必填且非空）；未知字段报错；两个只差大小写的技能名报错
  （macOS 上它们是同一个文件，索引会认错）；
- **索引段追加在 `AgentSpec.system_sections` 末尾**（不是改 `context/assembler.py`——
  装配器本来就会把规格里的段拼进请求）：identity / environment 两段不动，
  增删技能只让缓存失效一次；
- **装载期失败 = 报错退出**（退出码 2，点名是哪个文件、缺哪一节），不跳过、不静默接受；
- `SkillLoadedEvent`（`name` / `bytes` / `has_verification`）**不进上下文投影**：
  全文以工具结果进上下文，事件只是审计。

**M6-9 实验回答了 Q10 / Q11（只回答框架侧）**：
`src/meteor/testing/skills_experiment.py`（2×2：加载形态 × 验证范围，三个任务，
每格独立 FakeModel 与工作区）。数字是 `estimate_tokens` 估算（4 字符 1 token），
**只用于比较、不报绝对成本**：索引 27 tok / 全文 72 tok；每请求 system 前缀
**tool result 59 tok vs system section 103 tok**（注入形态每请求多付全文 − 索引 = +44 tok，
相对 ~1000 tok 的输入约 4%，**低于 20% 的显著差异阈值 → 无显著差异**）。
tool result 每请求 input 反而高约 10–14%（历史带着一次全文 + `load_skill` 那一步），
所以**成本不是决定性因素，结构才是**：注入形态的全文永远在稳定前缀里、不能回收；
tool result 可被标记 / 清扫（T3 里技能结果真的被扫掉、按需重载回来了）。

- **Q10（加载形态）→ 定稿：tool result**（`load_skill` 返回全文）。维持现形态；
  成本差异无显著差异，而"可回收 + 不占稳定前缀"是结构优势（对齐 ADR-0014 的
  "压缩交给模型、标记廉价清扫昂贵"）。
- **Q11（格式要求）→ 按调研结论采纳，效果待真实后端验证**：生产装载器确实拒绝
  缺"怎么验证做对了"一节的技能，且该约束直接决定那句验证清单进不进上下文
  （有则进、无则不）。**它是否提升完成率测不了**——不写成"实验证明有效"。
- **能测与不能测**：能测的是路由可达性、成本、验证一节是否进上下文、清扫 / 重载交互、
  格式约束；**路由准确率 / 遵循率 / 完成率测不了**（假模型按剧本回话，测遵循率是循环论证）。

**MCP**（M6-10 规范调研与测试基座、M6-11 客户端内核与 stdio 传输、M6-12 工具适配与权限门——全部已落地）

- **启动时一次性 `tools/list` 固定**，运行期不动态增删（`listChanged` 声明为 `false`）；
- 工具名命名空间化为 `mcp__<server>__<tool>`；走**同一条管道**，零特殊分支；
- `ToolAccess` **默认 opaque**（判定只能 ask / deny），不自动推断；
  配置可显式映射 `path_args`；
- **只做 tools**（resources / prompts / sampling / elicitation / roots / logging / completions
  不做——2026-07-28 已把 roots / sampling / logging 标为**弃用**）；**只做 stdio**
  （远程传输不在范围内）；**Q15 确认**：只做 tools 这一条在 2026-07-28 的
  `capabilities` 里就是"只声明 `tools`"，不需要别的协商；
- **本地服务器子进程与 `bash` 同等对待**：`child_env()` 收窄 + 沙箱包装
  （依赖 M6-5，沙箱线收口）；
- **Q14 确认**：只做 stdio，远程传输仍不在 M6 范围（远程要额外解决什么见下）。

**M6-11 / M6-12 落地时定下的几条细节**：

- **客户端只支持 `2026-07-28`**（不作 dual-era）：`start()` 发 `server/discover`；版本不匹配
  （`-32022`，或 discover 结果里没有我们支持的版本）→ `McpUnsupportedVersionError`（带
  `supported`）；对端不认识 `server/discover`（legacy）→ `McpLegacyServerError`（如实失败）。
  每个请求带 `_meta`（`protocolVersion` + 空 `clientCapabilities` + `clientInfo`）；
  `tools/list` **跟 `nextCursor`**（不跟会在工具多时静默丢后半截）。
- **四类失败分开**：`McpProtocolError`（JSON-RPC 错误 / 坏帧）、`McpToolError`
  （`result.isError`）、`McpTimeoutError`、`McpServerCrashedError`（进程退出 / 管道断，
  在途请求**立刻**失败，不等超时）。取消是 `CancelError`，原样上抛；
  取消与超时同时成立时**取消优先**，两者都会发 `notifications/cancelled`。
- **stdout 上的非 JSON 行**：记进 `stray_lines`（保留原文）并跳过——不让一条垃圾行把
  在途请求判死（真没回复由超时兜底）；单行上限 8 MiB（`StreamReader` 默认 64 KiB 太小）。
- **stderr 单独收**：后台任务读进有界环形缓冲（只留末尾 N 行）——不读会塞满管道、
  服务器卡死在写 stderr 上（有专门用例）。
- **关闭**：关 stdin → 等宽限 → `kill_process_tree` 清进程组（与 bash 同款；有"孙进程也死"用例）。
- **工具适配**（`mcp/tools.py`）：`mcp__<server>__<tool>`；`inputSchema` 原样用，但
  **先过校验器的关键字白名单**（`unsupported_keywords`）——不认识的关键字在注册时报错
  （`McpToolRegistrationError`，退出码 2），**不静默放过**；`path_args` 写错 / 重名同属装载期错误。
- **默认 opaque + `action="unknown"`**：判定只能 ask / deny。**为此改了引擎的一条语义**：
  此前 opaque 工具"没申请越界资源"就 allow；现在**只有 `action="exec"`（bash：有沙箱包住）
  能这样放行**，其余 opaque 一律 ask（与 `tools/base.py` 的 docstring 对齐）。免批只有一条路：
  配置里映射 `path_args`（规则只判有路径的操作，对 opaque 无路径的工具够不着）。
- **连接失败不致命**：记 `McpServerEvent(ok=False)` + 警告 + 横幅，会话继续（与沙箱降级同款）；
  **工具装载失败致命**（schema / `path_args`）——两者语义不同，别混。
- **服务器子进程与 `bash` 同款**：`child_env_from` 白名单（再叠加配置里显式给的 `env`）+
  `policy_for(boundary, extra_roots, constitutional_extra)` 沙箱包装（有沙箱时）。
- **`tools/` 不依赖 `mcp/`**（适配在 `mcp/`，接线在 `app/mcp_wiring.py`）：MCP 工具就是一个
  普通的 `tools.Tool`，管道里没有任何"如果是 MCP 工具就……"的分支。
- 记账：`McpServerEvent`（server / ok / tools / error / duration_ms）与
  `McpToolCallEvent`（server / tool / ok / error_kind / error / duration_ms），都不进投影。

**M6-10 调研出的、写 ADR 时不知道的事实（会影响 M6-11/12 的实现）**：

- **现行规范是 `2026-07-28`，而且它移除了 `initialize` 握手**——协议变成**无状态**：
  每个请求在 `_meta` 里带 `io.modelcontextprotocol/protocolVersion` 与
  `io.modelcontextprotocol/clientCapabilities`（可选 `clientInfo`）；服务端**必须**实现
  `server/discover`（`supportedVersions` / `capabilities` / `_meta.serverInfo` /
  `instructions?` / `ttlMs` / `cacheScope`）；版本不匹配回 **`-32022`**
  `UnsupportedProtocolVersion`（`data.supported` / `data.requested`）。
  `initialize` → `notifications/initialized` 是 `2025-11-25` 及更早（legacy）的做法。
  → **M6 的目标版本定为 `2026-07-28`**；legacy 服务器**不做 dual-era 回退**，探测到后
  报可读错误（如实失败）。
- **每个 `result` 必须带 `resultType`**（`"complete"` / `"input_required"`）；没有它的旧服务器
  结果按 `"complete"` 处理。列表类结果带 `ttlMs` + `cacheScope`。
- **工具错误分两种**：工具不存在 / 请求不合 schema → JSON-RPC 错误（`-32602`）；
  工具执行失败 → `result.isError = true`（规范原话：否则模型看不见、没法自我纠正）。
- **stdio**：一行一条 JSON-RPC 2.0、不能内嵌换行；服务端**不得**往 stdout 写非 MCP 消息
  （日志走 stderr）、不得往 stdout 写 request；取消是 `notifications/cancelled`
  `{requestId, reason?}`。
- **远程传输 = Streamable HTTP**（HTTP+SSE 已弃用），额外要解决：第二个网络出口
  （原则 5 的 `httpx` 门要扩到 `mcp/`）、授权（OAuth 2.1 同族：资源服务器元数据、PKCE、
  令牌存储、issuer 校验）、TLS、`Origin` 校验、三个 MCP 专用请求头
  （`MCP-Protocol-Version` / `Mcp-Method` / `Mcp-Name`）——这些是 M6-12b 的输入。

## 理由

- "只能加严"把扩展点与判定彻底分开：扩展点是额外的否决权，判定仍只由
  `permission/` 与规则给出——这样钩子崩溃不会变成放行（60/60 的实测正是这条路）；
- 契约放最底层让 `tools/` 与 `agent/` 都能用而不违反依赖方向；
- 显式注册 + 默认 opaque 是"保守但诚实"：MCP 工具的路径参数未知，
  假装能判定就是给模型一条没有宪法层的路；
- 只做 stdio 让原则 5 的网络门不必改动；代价是远程 MCP 留待后续。

## 代价

- 钩子不能用 shell 写，只能用 Python；闸门型钩子无法"放行"，放行只能靠规则；
- MCP 工具默认都要人点头（opaque），体验差，需要在工具说明书与横幅里解释；
- 技能目录在工作区外，装技能比"往项目里丢个文件"麻烦；
- 技能索引段进稳定前缀，增删技能会打掉一次缓存；
- 钩子的副作用**不在撤销范围内**（写前快照只覆盖 `write_file` / `edit_file`）；
- MCP 服务器中途新增工具需要重启会话。

## 局限

- 钩子的决策不进投影，所以**恢复 / 分叉不重放钩子**——历史轮次里钩子做过什么
  只能从日志事件看；
- 技能"有没有用"（路由准确率 / 遵循率 / 完成率）**未经真实后端验证**——
  M6-9 的实验只能验证框架侧（索引是否可达、成本、压缩交互）；要定它需要真实 API Key、
  至少 3 个真实任务与可判定的完成标准；
- **活锁检测不认 `load_skill`（M6-9 实测发现的缺口）**：`detect_livelock` 只认
  `read_file` 的成功结果（`metadata["path"]` 精确匹配），所以"技能全文被清扫后
  模型反复重载同一份技能"**不会**被活锁检测拦下。M6-9 只记录不改生产行为——
  补不补待后续决定（若扩，应把 `load_skill` 的成功结果也纳入同一套
  "清扫 → 重读同一路径 → 暂停"逻辑）；
- **没有操作系统沙箱（第 1 级）时 `bash` 仍能写技能目录**：自由文本命令判定不了，
  引擎只能拦住"申请 `grant_paths` 指向技能目录"这一种。这与"`bash` 能读 `~/.ssh`"
  是同一类问题，横幅第 1 级那一行已经如实说明；第 2 级下技能目录不是可写根，
  写操作由操作系统拒绝（有端到端用例）；
- 索引段在**装配期**烘进 `AgentSpec`：会话运行中增删技能要重启才生效；
- 技能目录不存在时**不创建**（不给没有技能的用户造目录），横幅会说出目录在哪；
- MCP 远程传输与 resources / prompts 未实现；
- **没有第 2 级沙箱时 MCP 服务器子进程以用户身份运行**（读得到 `~/.ssh`，与 bash 同类——
  有端到端用例如实断言；横幅第 1 级已说明）；
- MCP 服务器**中途新增工具不会出现在当前会话**（Q12 的代价，要重启）；
- 默认 opaque 的 MCP 工具**每次调用都要人点头**（有意的保守；映射 `path_args` 可免批）；
- MCP 客户端只支持 `2026-07-28`：**2025-11-25 及更早的 legacy 服务器连不上**（如实报错，不做 dual-era）；
- 钩子超时与判定超时都是 5 秒且都是**拍的**，未在真实场景实测；
- 超时之后钩子线程仍在跑（守护线程）：钩子若真的死循环，进程退出时那个线程被直接丢掉；
- 钩子在 `before_request` 上抛 `CancelError` 会穿出 `run_agent`（不吞掉取消）；
  前端共用的 `run_turn_with_sigint` 在**令牌确实已取消**时把它收敛成"本轮取消"，
  令牌没取消却抛 `CancelError` 的照常上抛——不把钩子自己的 bug 伪装成取消；
- 异常收尾的 turn 不触发 `after_turn`（见上）。

## 推翻条件

- 出现**必须由扩展点放行**的真实需求（例如某类工具只能在钩子里授权）
  → 那说明判定模型缺了一档，应该加**判定档位**而不是给钩子放行权；
- 真实模型数据显示技能索引段的全量注入收益明显高于按需加载
  → 重做 M6-9 实验，改加载形态；
- 真实后端显示"缺验证一节"的技能并不更差（或没人愿意写这一节导致技能集空掉）
  → 重新评估 Q11 的必填要求；
- 出现"清扫后反复重载同一技能"导致上下文反复膨胀的实测案例
  → 把 `load_skill` 纳入活锁检测（见局限）；
- MCP 服务器普遍需要运行期动态发现工具
  → 重新评估 `decoupling.md` 第 6 条，并给出"为什么显式注册不够"的具体证据；
- 远程 MCP 成为主要使用方式 → 补 M6-12b（网络门、鉴权、主机纳入判定与宪法层）。

## 相关

- [原理 07 · 扩展点](../../10-concepts/07-extension-points.md)
- [ADR-0006 · 边界内完全信任](0006-trust-boundary.md)
- [ADR-0018 · 权限判定、规则文件与审批接缝](0018-permission-and-approval.md)
- [ADR-0022 · 第 2 级沙箱](0022-sandbox-level-2.md)
- [解耦地图](../decoupling.md)
- [能力边界](../boundary.md)
