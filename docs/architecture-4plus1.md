# 4+1 架构视图

本文描述文档智能门禁的场景、模块职责、依赖、进程与部署。HTTP 路由和 SQLite 结构以自动化兼容契约验证。

## 总览

```text
浏览器
  |
  v
run.py 主进程
  |
  +-- Uvicorn + Flask + a2wsgi 请求线程 x16
  |
  +-- 独立任务 supervisor
        |
        +-- 动态任务进程，机器上限 max_task_processes=4
              |
              +-- TaskRunner
                    |
                    +-- 任务内 ThreadPoolExecutor 检查项并发
                    +-- 文档解析、图片/视频处理、模型请求

所有进程和线程
  |
  +-- SQLite WAL：任务队列、状态、配置、报告
  +-- instance/：上传文件、提取产物、日志、监督器状态
  +-- 外部模型服务：提供商认证、授权目录和 Chat Completions 兼容流
```

## 场景视图（+1）

### 提交和执行任务

1. Web worker 接收上传、校验文件类型、检查项和模型配置，保存源文件。
   用户端和管理端共用检查项选择组件：单文档选择方案后固定使用其中已启用的检查项；跨语种、图片和视频默认全选，多文档对照默认选择第一项，提交前校验至少选择一项。
2. Web worker 将任务和提交时的配置快照写入 SQLite，任务状态设为 `queued`，页面及时返回。
3. supervisor 在 SQLite 事务中认领任务，应用全局并发、单用户并发和机器级进程上限。
4. supervisor 通过 `app.bootstrap.task` 为每个已认领任务创建独立 Python 进程，保存任务 ID、租约令牌、PID 和进程创建时间，再通过标准输入授予执行许可。任务入口在应用初始化完成后报告业务就绪。
5. TaskRunner 在任务进程中读取任务快照，提取并保存文本或复用缓存，完成所需媒体预处理。文档任务在启动检查项前统一校验待执行 AI 检查的输入长度，超限直接标记为 `failed` 并记录实际字数与上限。
6. TaskRunner 通过任务内线程池并发执行检查项，持续写入进度和中间结果。
7. TaskRunner 将任务状态更新为 `completed`、`partial`、`failed` 或 `canceled`。
8. Web worker 从 SQLite 读取任务状态和报告并返回页面或下载内容。

### 取消和恢复任务

- Web worker 将运行任务标记为 `canceling` 并写入 `cancel_requested`。
- TaskRunner 每秒通过 SQLite 读取取消标记和执行权变化；Word 在段落、表格行与单元格边界检查取消，PDF 在页、表格及表格行边界检查取消，Excel 在行边界检查取消。
- supervisor 每 10 秒为存活任务更新 `lease_expires_at`，有效期为当前时间后的 90 秒。续约覆盖机器进程名额已满的状态。
- 受管理的任务在进程退出前持续占用机器、全局和用户并发名额；过期回收与队列认领排除这些任务。
- supervisor 观察到取消或执行权结束后给予 10 秒退出时间，再终止任务及其外部工具进程，3 秒后仍未退出则强制结束；确认退出后完成取消或恢复状态。
- supervisor 在 `instance/task-supervisor.json` 中原子保存进程身份，子进程收到启动许可后开始执行。新监督器先按 PID 和创建时间核验遗留进程，确认其退出后再恢复对应任务。
- supervisor 要求任务进程在创建后 60 秒内确认业务就绪；启动超时和就绪前异常退出在进程退出后写入明确失败原因。业务就绪后的长任务由租约持续管理。
- 状态文件原子替换遇到权限或文件共享占用错误时有限重试。执行许可依赖身份保存成功；进程终止和退出收尾尽力保存快照，写入失败时继续清理。
- supervisor 在停止服务时等待任务退出，随后终止剩余进程。未确认退出的进程保留身份记录供启动恢复使用。

### 管理并发配置

- `worker.max_task_processes` 定义机器级任务进程上限，默认值为 `4`。
- 管理页面的 `global_concurrency` 定义实际任务并发数，取值范围为 `1` 到 `max_task_processes`。
- supervisor 每轮从 SQLite 读取 `global_concurrency`，配置保存后立即影响新任务认领。
- `check_item_concurrency` 定义单个任务内部的检查项线程并发数。

## 逻辑视图

### 模块职责

| 模块 | 职责与入口 |
| --- | --- |
| `bootstrap` | `factory.create_app` 装配 Web 应用；`supervisor` 和 `task` 提供监督器及任务进程入口 |
| `contracts` | 任务类型、文件数量和输出条目限制等公共约束 |
| `infrastructure` | 本地配置、网络、日志、文件操作；`runtime` 创建进程应用上下文 |
| `persistence` | `connection` 管理连接，`schema` 管理初始化，`settings` 管理设置，`defaults` 管理默认检查项 |
| `identity` | 独立身份数据类型、IP 与 cookie_session 身份解析、管理权限定义与包含关系 |
| `transport` | 对外 HTTP 连接、响应等待、取消与中断 |
| `models` | 提供商与模型配置、模型发现、模型请求和流式协议 |
| `documents` | PDF、DOCX、表格和标记文本提取，图片提取、页面渲染与视频抽帧 |
| `checks` | 检查项目录、词表检查、链接校验、语种分析、报告证据约束 |
| `tasks` | 提交参数与结果、上传事务、调度认领、TaskRunner、进度、租约与文件生命周期 |
| `reporting` | 报告解析与规则过滤、人工复核、工作簿导入导出、统计缓存刷新 |
| `web` | 请求与响应适配、认证和权限编排、页面路由、模板和静态资源 |

### 服务与适配

Web 层将请求解析为 `TaskSubmission`，将提交服务返回的 `SubmissionResult` 转换为页面消息和跳转。模型服务显式接收用户主体，报告复核服务接收数据参数，工作簿服务返回文件内容。后台服务使用应用上下文访问数据库和日志。

用户任务、管理任务、模型管理、管理概览和系统设置分别注册路由。`web/__init__.py` 汇总注册过程；HTTP 路径、端点名称、认证、代理前缀和静态资源地址由兼容测试覆盖。

任务监督器通过 `app.bootstrap.task` 启动独立任务进程，子进程收到许可后调用 `tasks.runner.TaskRunner`。监督器的维护线程调用 `reporting.statistics` 刷新统计。任务执行按文本、图片和视频分工，文档提取和检查规则具有独立模块入口。

```mermaid
flowchart TD
    bootstrap[bootstrap 应用装配] --> web[web HTTP 适配]
    bootstrap --> tasks[tasks 任务生命周期]
    web --> tasks
    web --> identity[identity 用户身份]
    web --> reporting[reporting 报告]
    web --> models[models 模型服务]
    tasks --> reporting
    tasks --> models
    tasks --> documents[documents 文档处理]
    tasks --> checks[checks 检查规则]
    tasks --> infrastructure[infrastructure 运行基础]
    models --> transport[transport 外部 HTTP]
    identity --> transport
    checks --> transport
    models --> checks
    reporting --> checks
    checks --> persistence[persistence 持久化]
    models --> persistence
    reporting --> persistence
    infrastructure --> persistence
    identity --> persistence
    persistence --> contracts[contracts 公共约束]
```

完整依赖允许范围见 [开发与模块边界](development.md)。模块依赖保持单向，后台导入独立性由自动化测试验证。

### 持久化与查询

SQLite 使用 WAL，每个应用上下文持有独立连接，连接设置为外键约束开启、`synchronous=NORMAL`。数据库保存任务队列、配置、进度、报告、规则和复核统计；上传文件与提取产物保存在 `instance/`。

`persistence.schema` 统一维护索引定义。应用工厂在接收请求前完成表和索引初始化；新建表直接创建完整索引，已有表通过 `TODO(index-compat)` 区块补齐缺少的性能索引。补建及相关表的统计分析在初始化写事务中完成；索引完整时，索引检查只读取元数据。

- 用户列表使用类型、用户主体与创建时间组合索引；用户状态汇总使用类型、用户主体与状态覆盖索引；状态轮询按最多 100 个任务 ID 查询轻量状态和统计。
- 有活动任务时，列表和详情页每 10 秒局部更新。列表展示聚合执行阶段，详情页显示每项的等待、思考、输出和重试状态；检查项结束后隐藏标题状态。详情轮询通过版本标识复用已有报告，正文变化时更新对应结果区域，并保留展开状态与视频播放器。后台标签页、文本选择和控件编辑期间暂缓更新。
- 列表仅为多文档对照和跨语种任务读取分组元数据。轮询使用有效统计缓存，仅对已结束且统计过期的任务按主键检查报告存在性；报告写入通过触发器使缓存失效。
- 管理日期统计按支持的任务类型与日期范围使用现有索引。
- 模型配置按用户批量读取，模型选择按提供商主键与用户归属定位。列表与直接提交共用类型、版本和绑定校验。
- `model_credentials` 保存绑定及加密凭据、认证缓存。主密钥默认由 Web 首次启动时生成并保存到 `instance/model_credentials.key`，也可由环境变量 `DOCUMENTCHECK_MODEL_KEY` 提供。Web 和任务进程使用数据库中的指纹核对密钥。`model_provider_drafts` 共享短期连接指纹、有效期和验证状态，临时认证数据由各 Web 进程在内存中保管。
- [模型提供商扩展](model-providers.md) 按本地白名单从 `extensions/model_providers/<id>/` 加载。内置与扩展实现共用 v1 契约、出站策略和通用推理客户端。
- 任务认领先通过状态与用户索引定位各用户的有限候选，再执行并发限制与全局排序。
- 报告汇总在 SQLite 内聚合统计字段，页面同步准备最近最多 20 个任务；监督器使用主键游标，每轮检查最多 512 个任务、刷新最多 100 个过期报告。
- 文件清理通过部分索引定位已结束且文件尚未清理的任务，按清理时间分批读取元数据。
- 删除任务使用任务 ID 索引清理误报命中记录；启用规则及版本统计使用类型与更新时间的部分索引。

详细查询边界与验证方法见 [性能与容量验证](performance.md)。数据库的表、字段、索引和触发器以结构契约约束。

### 文档处理

PDF 文本优先通过 PyMuPDF 提取，按页按需使用 pypdf 回退；候选向量边线触发表格识别。PDF 空格修正使用线性字符遍历，词条位置查找使用页面和工作表标记的二分索引。

PDF 表格复用页面已有字符边界建立文字存在性索引，仅对含文字候选的单元格执行原生文本回退，同页表格共用文本对象。图片及有效绘图按中心坐标建立有序索引，保留空单元格、合并关系和非文本内容判定。

Word 按原文顺序遍历段落、表格与嵌套表格，合并单元格正文读取一次，覆盖位置注明继承关系。`xlsx`、`xlsm` 使用单个只读工作簿，流式解析同时保留缓存值与公式。读取范围由实际内容和链接决定，超链接按活动行范围和列范围定位，重叠范围保留声明顺序；行内空位保留，连续空白区域跳过。`xls` 使用 xlrd 按行提取。

图片检查的 PDF 文本提取跳过表格结构化，内嵌图片提取和页面截图按各自步骤执行；视频采样使用有界的两路 `ffmpeg` 抽帧，保留采样顺序和单帧失败回退。预处理结果持久化后供检查项和重试使用。

单文档、多文档对照和跨语种任务在后台提取文本后按实际模型输入预检长度，包含文件标记、分组标题与静态摘要，Skill 检查计入指令和参考资料。超限任务直接失败，源文件和已提取文本保留；通过后执行检查项，AI 请求前再次校验。重试复用文本并重新预检，已有结果保留。单文档 AI、词表与链接检查从可靠识别的第一章正文开始，排除此前模板内容；发布信息专项规则使用完整提取文本核对封面与修订记录。模型预检按实际检查范围计数，本地检查独立于模型文本上限执行。图片与视频按批次上下文校验，图片优先保留目标页，视频仅列出本批帧位置。

### 日志输出

应用、任务、模型和访问日志分别写入 `app.log`、`task.log`、`llm.log`、`access.log`，文件保留 INFO 及以上日志并独立轮转。控制台级别由 `logging.console_level` 设置，默认 WARNING，启动摘要和访问地址始终显示。Uvicorn 运行事件及异常写入 `app.log`，HTTP 请求由 Web 层记录访问日志。

各进程入口在应用依赖加载范围内记录未捕获异常。主进程和 Web worker 写入 `app.log`，调度器和任务进程写入 `task.log`；日志组件不可用时，标准库将诊断写入每进程独立的 `startup-<PID>.log`。进程异常同时输出到标准错误。

## 开发视图

```text
app/                              Python 命名空间包
  bootstrap/
    factory.py                    Web 应用装配
    server.py                     Uvicorn 启动与运行目录传递
    asgi.py                       Flask 工厂与 WSGI 请求线程池
    wsgi.py                       ASGI 分块传输、取消与超时
    supervisor.py                 监督器进程入口
    task.py                       任务许可、初始化和业务就绪入口
    diagnostics.py                入口异常记录与标准库启动诊断
  contracts/
    task_types.py                 任务类型与文档数量约束
    limits.py                     输出数量约束
    records.py                    行字段、编号与 JSON 数据读取
    check_profiles.py             检查方案与别名
    user_domains.py               用户域约定
  infrastructure/
    config.py                     本地配置读写
    runtime.py                    配置、资源定位与进程应用上下文
    subprocesses.py               Python 解释器与子进程环境
    logging.py                    应用日志
    network.py                    网络配置与访问地址
    files.py                      文件系统操作
  persistence/
    connection.py                 SQLite 连接与时间
    schema.py                     表结构初始化
    settings.py                   设置、用户名与任务记录操作
    defaults.py                   默认检查项与配置同步
    check_item_pool.py            检查项池及引用关系
    check_profiles.py             方案、排序和版本校验
    permissions.py                用户登记与授权
  identity/
    models.py                     用户身份数据
    service.py                    IP 与 cookie_session 身份解析
    cookie_session.py             Cookie 转发换取用户信息与缓存降级
  transport/
    http.py                       HTTP 会话、传输监测与连接中断
  models/
    service.py                    提供商与模型配置
    providers/                    v1 契约、加载与分发、凭据、认证、草稿和任务快照
    discovery.py                  模型发现
    client.py                     推理请求、流式响应与取消
    payloads.py                   请求参数与能力适配
    prompt_templates.py           模型提示词及输出约定
    streaming.py                  分块回复解析与内容提取
    provider_errors.py            服务错误与可重试性判断
    session_pool.py               HTTP 会话复用、额度与取消
    errors.py                     请求错误及取消协议
  documents/
    extraction/                   PDF、DOCX、表格与标记文本解析
    images.py                     图片提取与页面渲染
    videos.py                     视频抽帧
  checks/
    catalog.py                    检查项目录与排序
    common_terms.py               常用词规则
    sensitive_terms.py            敏感词规则
    term_files.py                 词表文件读取
    term_cache.py                 词表缓存与并发加载协调
    term_locations.py             文档位置索引
    hyperlinks.py                 链接校验
    text_language.py              语种判断
    language_consistency.py       跨语种静态分析
    cross_references.py           图表编号存在性校验
    guardrails.py                 证据约束
  tasks/
    submission.py                 提交数据、验证、文件入库与任务事务
    files.py                      上传路径、任务文件与清理辅助
    supervisor.py                 调度、续约、恢复与任务进程管理
    activity.py                   轻量执行状态、单项取消信号与令牌隔离
    selection.py                  检查项快照解析与本次重试范围
    retries.py                    批量与单项手动重试校验及排队
    processes.py                  独立任务启动、就绪确认、快照与进程树退出
    runner.py                     任务生命周期与检查项调度
    model_output.py               模型输出记录与增量读取
    runtime/
      preprocessing.py            文档、图片、视频与多文档预处理
      document_inputs.py          模型与本地规则输入视图
      document_checks.py          单项执行、取消和结果处理
      document_rounds.py          多轮执行与成功轮次复用
      term_checks.py              本地词表检查
      report_validation.py        检查报告结构验证
      model_requests.py           任务内模型鉴权失败共享与请求停止
      snapshots.py                并发结果快照、进度心跳
      image_checks.py             图片检查编排
      video_checks.py             视频检查编排
      multimodal_protocol.py      多模态请求与结构化结果
      multimodal_common.py        批次、输入与摘要
      common.py                   配置和结果合并
      state.py                    进度、取消、租约与结果状态
      artifacts.py                产物统计与清理
  reporting/
    constants.py                  报告字段、状态和导出定义
    structured_json.py            结构化回复解析与完整条目恢复
    items.py                      条目字段、标识与计数
    identities.py                 检查项内唯一条目标识
    matching.py                   文本相似度、去重与排序
    rounds.py                     多轮归并、来源展示与跨检查项分组
    service.py                    展示规则与报告准备
    review_state.py               审核事件读取、指纹与状态计算
    reviews.py                    初审、终审及进度缓存
    suppression.py                误报依据、规则、匹配和命中
    excel.py                      工作簿生成与标注回填
    statistics.py                 统计聚合与后台刷新
  web/
    auth.py                       认证路由与权限
    task_routes.py                用户与管理员任务路由、页面及操作入口
    models.py                     模型配置请求适配
    settings.py                   设置路由、页签和方案操作
    check_items.py                检查项编辑、排序和 Skill 包
    suppression_rules.py          误报规则管理
    final_reviews.py              终审队列和单任务终审
    runtime_settings.py           运行参数、文件缓存及 IP 标记
    overview.py                   管理概览
    task_lists.py                 分页列表与状态响应
    task_activity.py              执行状态、取消与实时输出
    task_queries.py               范围校验与任务按需读取
    task_actions.py               任务取消、删除、重试与批量操作
    task_media.py                 文件下载、媒体与视频响应
    submission.py                 上传请求与提交结果适配
    reports.py                    报告复核、导出与回填响应
    presentation.py               模板上下文与异常响应
    observability.py              访问日志与健康检查
    formatting.py                 Markdown 展示
    common.py                     请求辅助
    constants.py                  展示约定
    frontend.py                   Vite 资源解析与组件展示协议
    templates/                    页面、报告片段与共享组件
    static/frontend/              manifest、哈希脚本与主题样式
frontend/src/
  app/                            Vue 外壳、页面注册与主题
  pages/                          按需加载的页面入口
  features/                       任务、模型、报告、设置和权限交互
  components/ui/                  Vue 控件与原生 DOM 适配器
  api/                            同源请求、会话和资料同步
  styles/                         语义变量、控件与页面布局
run.py                            跨平台 Web 与监督器启动入口
scripts/benchmark_internal.py     隔离环境 HTTP 并发压测
scripts/benchmark_documents.py    文档提取压测
scripts/benchmark_reports.py      报告查询、导出和回填压测
scripts/benchmark_workspace.py    项目内压测目录管理
tests/                            行为、兼容、依赖和性能回归
```

所有 Python 源码归属模块目录。Web 工厂以明确资源路径加载 `web/templates/` 和 `web/static/`；后台进程只装配运行上下文。源码、模板和运行数据目录分别承担代码、展示和持久化职责。

浏览器使用 Vue 3、TypeScript 和 Vite 构建的多页组件前端。Flask 生成权限过滤后的导航、任务表单与报告片段，Vue 挂载应用外壳和业务组件，页面注册表按需加载其余交互模块。前端请求统一经过 `api/client.ts`。Node.js 用于开发、测试和构建，运行时由 Flask 提供 manifest 对应的生产资源，部署支持应用路径前缀。详见 [前端开发](frontend-development.md)。

## 进程视图

### 进程和线程角色

| 角色 | 默认数量 | 执行内容 |
| --- | ---: | --- |
| Web 服务（run.py 主进程） | 1 | Uvicorn 监听端口，使用 Flask 应用和事件循环处理 HTTP 请求 |
| a2wsgi 请求线程 | 每个 Web 进程 16 | 执行 Flask 请求 |
| Web 父进程监测线程 | 每个多进程 Web worker 1 | 等待父进程句柄，父进程意外退出后关闭当前 worker |
| 任务 supervisor | 1 | SQLite 队列调度、任务进程管理、续约和恢复 |
| 监督器监测线程 | 服务主进程 1 | 已就绪的调度器异常退出时按退避间隔重新启动 |
| supervisor 维护线程 | 1 | 文件清理和报告统计缓存刷新 |
| 任务进程 | 最多 4 | 一个独立模块进程执行一个任务 |
| 任务启动状态读取线程 | 每个任务进程 1 个，位于监督器 | 消费子进程输出，记录启动阶段并接收业务就绪信号 |
| HTTP 传输监测线程 | 每个在途对外请求 1 | 模型、链接和身份查询的响应期限与取消信号 |
| 任务取消监测线程 | 每任务 1 | 读取取消标记与执行权变化 |
| 任务内检查线程 | 按 `check_item_concurrency` | 一个任务内并行执行检查项 |

任务 supervisor 由 `run.py` 通过 `app.bootstrap.supervisor` 创建为独立 Python 子进程，再启动 Uvicorn。Web worker 和监督器通过 `DOCUMENTCHECK_ROOT_DIR` 继承运行根目录，读取相同的配置和数据库。父进程通过标准输入管道通知监督器退出，监督器完成任务进程清理；进程存活使用 psutil 检查。任务进程通过 `subprocess.Popen` 直接启动 `app.bootstrap.task`，任务 ID 由命令行传递，租约令牌通过标准输入的许可消息传递，运行根目录由环境变量继承；每个进程自行创建应用对象和数据库连接。

Windows 虚拟环境中的监督器和任务进程通过基础解释器直接启动，使用 `__PYVENV_LAUNCHER__` 保留虚拟环境。统一的解释器选择函数保证父进程持有实际 Python 进程 PID；监督器使用该 PID 完成就绪、存活检查和退出处理。

Web 请求线程、任务进程和任务内检查线程都使用 Python 原生线程或进程。外部模型请求属于 I/O 操作，线程在等待网络响应时释放执行资源；文档解析和视频处理在独立任务进程中运行。

`server.web_workers` 默认为 1，Web 请求在启动进程中执行。显式设置大于 1 时，Uvicorn 创建相应数量的 Web 子进程并管理异常重启。Windows 父进程先建立非阻塞监听。子进程仅在复查监听队列和取出连接时使用非阻塞互斥锁，接收与发送正文由 asyncio 协调。慢上传先在事件循环内排队，多线程配置为页面请求保留一个处理名额。

## 物理视图

### 单机部署

```text
客户端
  |
  v
可选反向代理（Nginx 等）
  |
  v
run.py（Uvicorn + Flask + a2wsgi）
  +-- task supervisor + task processes
  +-- instance/document_check.sqlite3
  +-- instance/uploads/
  +-- instance/extracted_images/
  +-- instance/logs/
  |
  v
外部模型服务
```

服务使用 Python 3.12 及以上版本，通过 `uv run python run.py` 在 Windows 和 Linux 启动 Uvicorn 与 a2wsgi。`config.yaml` 保存监听地址、端口、Web worker/线程数和任务进程上限。`uv.lock` 固定 Python 依赖版本。视频任务还需要系统提供 `ffmpeg` 和 `ffprobe`。

### 并发边界

- Windows 和 Linux 的 Web 请求线程容量均由 `web_workers × web_threads` 决定，默认 `1 × 16`；单进程配置直接在启动进程中提供 Web 服务。
- 任务并发容量由 `global_concurrency` 提供，并受 `max_task_processes` 约束。
- 单任务检查项并发由 `check_item_concurrency` 提供。
- 单文档 AI 检查轮数由 `document_check_rounds` 与 `document_check_max_rounds` 提供提交默认值和选择上限，并保存到任务文档元数据。各检查项在线程内顺序执行检查范围内的独立正文检查，由报告服务归并并记录来源轮次；本地规则执行一次。
- SQLite 事务负责任务认领和状态转换，文件系统负责上传文件与提取产物。
- 模型服务连接数量还受任务数量、检查项并发和模型服务端限流共同约束。

## 设计约束

- Web worker 只处理 HTTP 请求和轻量数据库操作。
- supervisor 统一管理后台任务进程，系统同时运行一个 supervisor。
- 任务状态、取消信号、租约和中间结果写入 SQLite，跨进程可见。
- 新任务保存公开连接和模型快照，执行时按用户、类型、提供商和绑定 ID 取有效凭据。
- `/health/live` 检查 Web 响应能力，`/health/ready` 同时检查 SQLite、运行目录和 supervisor 状态。

### 检查项状态与取消

任务执行状态使用 `settings` 中的 `task_activity:<task_id>` 键保存紧凑 JSON，包含执行令牌、任务阶段和检查项阶段。此记录只承载临时状态，不保存正文、思考内容或凭据。读写按主键定位，状态变化时写入，取消、检查项开始与完成在短事务内串行判定。排队阶段也可写入取消意图，监督器在认领事务内将记录绑定到新执行令牌；重试时清理上次执行记录。任务正常收尾、监督器回收或删除时清理记录；执行令牌隔离不同运行，读取只接受当前活动任务的记录。

任务取消监测线程每秒读取一次整任务和检查项信号。文档、多文档对照及跨语种检查为每项维护独立取消事件，用户通过标题旁的“取消执行”及确认气泡提交取消；待执行项在取消事务中直接进入已取消状态，页面立即展示取消结果和重试按钮；线程池每秒清理已取消的排队 Future 并保存结果，无须等待其他检查项结束。取消与检查项开始共用短事务，已经开始的项先进入取消中；LLM 响应收到取消后关闭连接并停止重试，本地检查返回时确认取消；其他检查项保留执行。标题状态带“状态：”前缀，结束后隐藏。图片、视频保持合并请求，仅提供整任务取消。已取消或失败的检查项提供“重试”：文档任务复用当前线程池，旧执行退出后才重新提交；已结束的任务通过调度队列执行单项，图片和视频也在结束后重试单项。任务列表的“重试”和详情页的“重试未完成项”批量执行失败及主动取消项，全部取消的任务同样支持；成功结果与标注保留，提前中断任务在原执行范围内补跑无结果项。重试先在写事务外解析快照和报告，再在短事务中复核执行令牌、任务状态、文件及报告版本，排队时初始化执行编号。每次执行使用独立编号和取消事件，模型参数与检查提示取自任务快照；重试核对原绑定、提供商可用性及配置版本，按原绑定使用当前凭据。线程池在短事务中接收重试或进入结果整理，保证已接收的重试获得执行；其余结果与标注继续保留。

LLM 适配层通过 `on_activity` 回调报告等待、思考、输出与重试阶段。模型请求常规失败时最多自动重试两次，分别在失败后等待 2 秒和 4 秒；等待期间支持取消。`on_output` 独立传递模型返回的思考、正文和请求边界，供输出记录模块追加保存。展示逻辑以 Chat Completions 响应字段为依据，所有模型及自定义别名共用同一采集、保存和增量展示流程；输出展示与请求重试策略分别处理。开启思考时的纯思考上限为 64,000 段或 128,000 字符，关闭思考时为 64 段或 256 字符。模型生成、连通性测试和模型列表拉取的连接等待上限为 10 秒；读取等待使用独立的 `request_timeout`，覆盖等待首次响应及有效正文或推理片段的间隔。任务没有统一的总执行时限；90 秒租约用于执行权与失联恢复。

文档、多文档对照及跨语种任务通过 `TaskModelAccess` 共享本次执行的模型鉴权状态。明确认证过期且尚未输出时，由提供商在宿主锁内刷新，最多重发一次并计入请求预算。无权限、凭据无效或最终认证失败时，停止本任务后续模型调用，唤醒重试等待并中断等待响应头或流式正文的连接。连接阶段使用 10 秒连接超时，流读取阶段按有效正文及推理内容刷新等待期限。该状态按任务执行隔离，用户取消独立处理，本地规则继续运行，成功轮次和检查结果保留供报告与手动重试使用。


### 模型输出查看

`tasks/model_output.py` 将响应按任务追加到生成产物目录的 `model-output-<task_id>.jsonl` 文件，共享缓冲和写锁，按 0.25 秒或 4,096 字符批量写入，请求结束时刷新尾部。合并请求关联多个检查项并保存一份文本；重试与补偿请求使用独立流标识。文件参与磁盘统计、保留期清理和任务删除，数据库表结构保持一致。

管理员与用户的 `GET /tasks/<id>/model-output?cursor=<字节位置>` 接口沿用任务访问权限，按主键检查归属和状态，每次从游标读取至多 64 KiB 的完整记录。该短请求独立于 10 秒报告刷新，展开时约每秒读取增量，追赶已有记录时连续分页；活动任务折叠时通过 `state_only=1` 仅读取轻量检查状态，后台标签页暂停同步。浏览器为每项保留最新请求的思考和正文，以文本节点追加内容，并保留展开状态与页面位置。手动重试响应后立即清空该项旧错误和输出，自动重试随轻量状态同步清理；事件中的检查项执行编号隔离旧请求迟到的输出，报告继续每 10 秒更新。

### 任务列表筛选与局部更新

`web/task_lists.py` 为个人任务和全部任务复用状态、标注状态与关键词筛选。个人任务查询以 `owner_subject` 和任务类型限制范围，全部任务查询按任务类型和授权提供；分页计数与记录查询使用相同条件。个人任务的关键词只在文件名中按文字包含匹配，全部任务同时匹配用户信息；对照任务通过 SQLite JSON 函数读取 `groups[].files[].original_filename`，候选范围由任务归属与类型限定。标注筛选查询统计缓存，请求线程最多准备当前用户最近 20 条记录，历史统计由监督器维护。

列表 GET 的 `_partial=1` 仅渲染统计与任务列表片段，并省略新建任务区域及其模型、检查项查询。`frontend/src/features/tasks/list.js` 处理两端的筛选、分页、前进后退、手动刷新与 10 秒自动刷新；按请求版本丢弃过期响应。页面复用表头和未变化的任务行，维护 URL、列宽、勾选、横向滚动及页面视口，保留独立的 Vue 任务创建组件。共享筛选与刷新模板保持五类任务界面一致。
