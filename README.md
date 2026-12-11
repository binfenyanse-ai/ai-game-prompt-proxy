# proxy_webui_v3 使用说明

v3 是 v2 的重构版：`proxy_webui_v2.py` 一个字都没动，v2 现在只作代码参考，不运行。

# 界面截图
<img width="999" height="1278" alt="2026-12-11_220723" src="https://github.com/user-attachments/assets/b0482fd2-b39a-4fbd-8c73-7ba366b98ef5" />


## 启动

```
C:\Users\disllusion\AppData\Local\Programs\Python\Python313\python.exe proxy_webui_v3.py
```

也可直接双击 `自启动.bat`（用的是 PATH 里的全局 python，已确认带 flask）。

界面：http://127.0.0.1:8096/（端口取自 `binfenconfig/config.ini` 的 `proxy_listen_port`，改完需重启）

**启动后 5 秒会自动打开界面**：用的就是 `[proxy]` 里配置的监听地址/端口（`0.0.0.0` 这类通配地址会自动换成本机 `127.0.0.1`，否则浏览器打不开）。不需要这个行为就把 `main()` 里那行 `open_webui_later(RUN_HOST, RUN_PORT, 5)` 删掉。
把 agent / 客户端里的 `base_url` 改成 `http://127.0.0.1:8096/v1` 即可。

## 文件与目录

| 路径 | 作用 |
|---|---|
| `proxy_webui_v3.py` | 主程序（引擎 + 路由 + 转发） |
| `webui_v3.html` | 界面（独立文件，改界面不用动 py，刷新即生效） |
| `binfenconfig/config.ini` | **表单默认值 + 全局设置**（WebUI 上那套值就存在这，点“保存配置”写入） |
| `binfenconfig/rules.json` | **规则唯一真相**（“保存规则”写入，转发时按它执行） |
| `binfenconfig/devices.json` | 局域网设备（按 IP/CIDR 分流） |
| `binfenconfig/gpu_throttle.ini` | GPU 低负载限流配置（不存在即未启用） |
| `binfenconfig/export/` | 旧 JSON 快照目录，v3 改造后不再写入（可留可删） |
| `binfentext/*.ini` | **单条规则 ini**：导出落这里、导入从这里选，也是跨机分享的载体 |
| `smoke_test_v3.py` | 自包含冒烟测试（假上游 + test_client，15 组用例） |

## 报文捕获：默认关，要用才开

面板「最新报文捕获」标题右边有个状态标签 + 一个按钮：

- 默认 **未捕获** —— 只按规则替换，不攒任何报文（不占内存、不产生碎片文件），这是日常跑规则的常态；
- 点「开始捕获」→ 状态变 **捕获中**，此后的请求/响应才进环形缓冲（最多 20 条，可在 `proxy_exchange_buffer` 调）；
- 点「停止捕获」→ 立刻停记，**已有记录保留可看**（方便先抓一次、再对着看）；
- 捕获是**运行时开关**，重启程序自动回到「未捕获」，不会悄悄一直开着。

接口：`GET /api/capture` 查状态；`POST /api/capture {"enable":true|false}` 切换。

## 拼接外延：一眼看出"拼上去错没错位"

每条命中记录除了 `old >>>` / `new >>>`，还多一段 **拼接外延**：在**重新打包后、真正要发给模型的那一版报文**里，量替换点**前面 24 字符**与**后面 24 字符**。空白一律显形（空格→`·`、换行→`\n`、回车→`\r`、制表→`\t`）。

```
  拼接外延（坐标系：打包后报文（最终发给模型））
    上: ·},{"role":"system","content":"
    ▼ 替换点（新值从这里开始）
    下: \n\n## 角色属性\r\n-·**身份**：男。
```

关键是**坐标系**和明细链路对齐：捕获原文 → 规则命中判定 → 改 → **重新打包** → 模型。外延不是从原始报文里截一段，而是在"改完、拼好、马上要发出去"的那一版上量的：

| 场景 | 外延取自 |
|---|---|
| `literal` / `path` | 重新打包后的报文（替换点前后紧邻字节） |
| `anchors` | 重新打包后的报文，而且落在**真正被改的那一小段**上（锚点区间起止换算进转义后的字段坐标，所以看到的是 `## …` 两侧，不是整个字段的首尾） |
| 响应侧 `tool_arguments` | `tool_calls arguments（打包后）` |

因此：

- 多条规则同时命中时，先命中的那条的外延会**跟着后一条造成的位移一起平移**，最终仍对齐"最后发出去的那一版"；
- `anchors` 改的是 system 里的文档，外延里能看到 `\n` 这种转义形态 —— 这就是模型收到的真实字节，能直接判断"多按的回车有没有漏到报文里"；
- 整体 JSON 校验失败会整条回滚，但外延仍会记录（正好用来定位是哪段拼接把 JSON 搞坏的）。

## config.ini 长什么样

三段，每个键上方一行注释写着它在 WebUI 上对应哪个标签，改文件不会认错行：

- `[proxy]` —— 服务地址/端口、控制台详细模式、SSE 逐帧打印、报文缓存条数
  （键名 `proxy_listen_host` / `proxy_listen_port` / `proxy_console_detail` / `proxy_print_raw_sse` / `proxy_exchange_buffer`）
- `[upstream]` —— 外援 API（`upstream_api_base` / `upstream_api_key` / `upstream_api_model`）
- `[rule_default]` —— 表单默认值，**键名与 rules.json 一字不差**（`name/enabled/side/mode/target/match_type/match_value/scope/use_regex/block_start/block_end/keep_marks/require_keywords/find/replace/replace_all/path/value/inner/comment`）
- 文件末尾一段 `persona_text = <<< ... >>>`，是 anchors 模式要粘进去的人设正文（只写这一次，不会再出现重复份）

约定：布尔统一 `1` / `0`；注释只整行写（`;` 开头），不写行尾注释；`value`（path 模式的新值）以单行 JSON 存放，字符串会带引号。读取时兼容 v2 的老键名（`api_base` / `listen_port` / `console_mode` 等），但程序永远只写新键名。

## 七个按钮各干什么

| 按钮 | 语义 |
|---|---|
| 保存规则（添加/更新） | 把当前表单这一套存进 `rules.json`，立刻生效；**不写 config.ini** |
| 保存配置 | 把当前表单这一套写进 `config.ini` 当默认值（含接口地址/密钥/模型/监听地址端口）；**不动 rules.json** |
| 清空表单 | 只把「规则」字段恢复默认；**接口地址/密钥/模型/监听地址/端口保留**（那些是全局设置，不属于规则） |
| 重新读取 config.ini | 从 `config.ini` + `rules.json` 重新加载，界面回到磁盘真实状态（规则列表也一起刷新） |
| 导出为ini | 当前表单 → `binfentext/<规则名>.ini`（单条规则，可发给别人、可跨机复用） |
| 导入ini（覆盖当前配置） | 选一个 ini，覆盖表单默认值并写回 `config.ini`（不动 `rules.json`） |
| 批量导入规则INI（多选） | 多选 ini → 按规则名合并进 `rules.json`；同名跳过；当前模式该填的那套为空判无效 |

保存配置点下去之后**不会把表单重新灌一遍**（旧版会 `reloadConfig()` 回填，看起来像"读取"）。现在是 POST 完再 GET 回读比对：一致就提示“已写入 config.ini”，关键项被规范化就点名提示，改端口/地址则提示需重启。

两个目录的分工：`binfenconfig` 是“本机正在用的数据”，`binfentext` 是“可分享的规则文件”。所以导出/导入/批量导入全都围绕 `binfentext`，而保存配置/保存规则只动 `binfenconfig`。

## 两条硬要求怎么落地的

**1. 全量显示**

- 请求：方法、路径、query、**全部头部**（含 `x-api-key` / `anthropic-version` 这类自定义头）、**原始字节逐字节原文**、解析后的**全部键**（无白名单，自定义字段 `tools_test`、`x_custom_field` 一样打）。
- 非流式响应：原文 + 全部键（`usage` / `finish_reason` / `logprobs` / `tool_calls` / 私有字段）。
- 流式响应：**跨块重组后**重建完整结果（content、reasoning、合并后的 tool_calls、usage、finish_reason、帧数），不再丢帧。
- 只有两类东西不展开：二进制载荷（看 Content-Type / 解码判定）、超长 base64（>4KB 的密文块）。其余一字不省。
- 控制台之外还有 WebUI「最新报文捕获」面板，保留最近 20 次，点开看请求原文 / 响应 / 替换记录。

**2. 替换绝不错位**

新报文 = `原文[0:span_start] + 新片段 + 原文[span_end:]`，**只切这一刀**，其余字节逐字节不变。
三种边界语义，各自有唯一性断言，任一不满足就**跳过这条规则、原样透传并告警**，绝不发半截：

| 模式 | 用途 | 断言 |
|---|---|---|
| `anchors` 锚点对 | 文档段落（`## analyze` → `### Instructions` 之类） | 起始标记必须唯一；结束标记必须在起始之后；区间内必含关键词（可选） |
| `literal` 整串字面 | 你手里有原文的**确切字节**，如 `"strict": false` | 出现次数必须为 1（或显式勾选"全部替换"） |
| `path` 结构路径 | JSON 字段，如 `tools[0].function.strict` | 路径命中必须唯一 |

`anchors` 在 JSON 报文里是**先解码文本字段再定位**的：报文里的换行是 `\n` 两个字符，直接在原文上按标记切会切错，所以程序先把这个字符串字段解出来、在真实文本上找标记、改完只把这一个字段重新转义写回。其余字段一个字节不动。

## 四个常用写法（对着 analyze 场景）

**① 改 tools 里的小字段**
- 模式 `literal`，查找 `"strict": false`，替换 `"strict": true`

**② 改 system 里 `## analyze` 那一整段说明**
- 模式 `anchors`，起始 `## analyze`，结束 `### Instructions`，替换方式选「连起止标记整段替换」，替换文本写你要的新说明（真实换行直接粘，转义交给程序）

**③ 改整个工具的 JSON 元素**
- 模式 `path`，路径 `tools[0].function`，新值贴完整的 function 对象（`{"name":…,"description":…,"parameters":{…},"strict":false}`）——**新值必须是 JSON 字面量**，字符串带引号、布尔 `true/false`
- 只改单个字段就用 `tools[0].function.description` / `tools[0].function.name`
- 下标认位置不认身份，增删工具后要复核；不想猜下标就改用 ③-b

**③-b 按名字抓元素（不用猜下标、方便跨 PC 复用）**
- 路径 `tools` 或 `tools[*]`（两种写法等价），筛选键 `.function.name`，筛选值 `analyze`，新值贴整个元素 `{"type":"function","function":{…}}`
- 检索方式就是顺序查表：从 `tools[0]` 起逐个比 `.function.name`，**命中第一个就锁定**，用它当下标把**整个元素**换成新值；后面元素没命中就继续，查到数组末尾还没有 → 记 `miss`（原样透传）
- 同一个值出现多次**不报错**，取顺序第一个，并在 detail 里注明`；另有 N 个同值元素，按顺序取第一个`
- 筛选键可以是任意相对键路径（`.function.name`、`.name`、`.function.parameters.title`…），值按字符串比较（`true/false/null` 也按字面认）
- 0 命中 → `miss`；没有这号键/路径走不到数组 → `error`（原样透传）
- 这条规则会随导出/导入/批量导入一起走：`filter_key` / `filter_value` 存在 config.ini 和单条规则 ini 里

**④ 改回文里的调用命令（`arguments`）**
- 作用域「响应侧」，回文目标 `tool_calls 参数`，模式 `path`，路径 `max_depth`，新值 `4`
- 流式下程序会把分片 arguments **攒齐 → 替换 → 一整帧发出**，不会出现"先发一半再补"

**④-b 一轮里多个工具都有同名参数时，只改其中一个**
- 流式下**每个 tool_call 的 arguments 各自独立改写**，规则天然按调用分开执行；代价是"同名键遍地开花"。
- 收窄用两个开放式字段：**调用条件键**（相对当前调用对象，如 `.function.name`）+ **调用条件值**（如 `analyze`）。键写的是**任意相对键路径**，不绑定 `function.name`：`.function_call.name`、`.type`、`.name`、`.function.parameters.title` 都能用。
- 键留空 → 该规则对所有调用生效（旧行为）。值留空 → 只要求"这个键存在"就命中。
- 键不存在 / 值不符 → 该调用**跳过**，不记 `miss`、不写替换记录（不会刷屏）。
- 例：同一轮里模型同时调 `analyze`（`{"path":".","max_depth":3}`）和 `search_code`（`{"q":"foo","max_depth":5}`）
  - 条件留空 → 两个都变 `max_depth:0`
  - 条件 `.function.name` = `analyze` → 只有 analyze 变 0，search_code 的 5 保留
  - 条件 `.type` = `function` → 两个都命中（这就是"开放式"的好处：换个维度筛）
- 只对**流式** `tool_calls 参数` 有效；非流式不用它，那里靠路径里的 `[*]` + 筛选键 `.function.name` 定位。
- 字段名 `call_filter_key` / `call_filter_value`，写进 config.ini 的 `[rule_default]` 和单条规则 ini，导出/导入/批量导入都跟着走。

**④-c 同一个 arguments 里出现两个同名键**
- 写 `max_depth` → 只命中**根层**那个；写 `opts.max_depth` → 命中嵌套里的那个。
- 只有**同一层**出现两处同路径命中才会报"路径不唯一"，那时用 `[*]`+筛选或具体下标。

**⑤ 改回文正文（非流式）**
- 作用域「响应侧」，回文目标 `content`，模式 `path`，路径 `choices[0].message.content`

## 一条规则只填一套字段（防歧义、防暗改）

这是硬规矩，程序里也是强制执行：

| 模式 | 允许带的内容字段 | 其他字段 |
|---|---|---|
| `literal` | `find`、`replace`、`replace_all` | 一律清空 |
| `anchors` | `block_start`、`block_end`、`keep_marks`、`require_keywords`、`persona_text` | 一律清空 |
| `path` | `path`、`filter_key`、`filter_value`、`value`、`inner`、`call_filter_key`、`call_filter_value` | 一律清空 |

每条规则还都带这几个**共通字段**（不属于任何模式）：`name`、`enabled`、`side`、`target`、`match_type`、`match_value`、`scope`、`use_regex`、`comment`。

落地点：

- `norm_rule()` 末尾调 `_strip_inactive()`：**读 / 存 / 导入 / 导出 / 设备专属规则**任何一条路径进来，非当前模式的内容字段都被清成空值。所以 `rules.json` 里不可能再出现"path 规则里躺着人设块"这种脏数据；手动改 json 混填，加载时也会被清掉。
- `_rule_has_payload()` 按模式判有效：`literal` 看 `find`、`path` 看 `path`、`anchors` 看 `persona_text`。**别的模式的残留不再冒充"有效规则"**（批量导入时"空内容判无效"就靠它）。
- 规则列表只渲染当前模式那套：`path` 只显示路径/筛选/新值（新值超 80 字截断加 `…`），`literal` 只显示查找/替换（各截 60 字），只有 `anchors` 才显示人设正文。
- 表单「边界方式」下面有一行提示：保存时只保留当前模式那套字段——**切换模式后保存，会把另一套输入清掉**，这是有意的（否则残留会成为"隐藏的第二行为"）。

要同时改工具说明和世界书正文，就存成**两条**规则（一条 `path`、一条 `anchors`），别塞进一条。

## 已知边界（明确不做的事）

- 流式 `content` 是**逐帧替换**，不做跨帧拼接匹配（跨帧拼接是错位的第一来源）。要改整段正文请用非流式。
- 不做结构指纹 / 规则绑定指纹 / 全文 diff，也不 Mock 写死回文。
- 不把流式整体转成非流式再打包（会牺牲首字延迟、撞客户端超时、废掉限流器）。
- `/v1/*` 下非 `chat/completions` 的路径：只做**全量捕获 + 原样透传**，不做替换——先看清再决定。
