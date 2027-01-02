# 前端开发与组件

前端使用 Vue 3、TypeScript strict 和 Vite，采用服务端多页入口与组件挂载。Flask 负责身份、权限、页面路由、原生表单提交和报告片段；Vue 负责应用侧栏、主题、任务创建、文件选择、模型清单、密码输入和通知。服务端片段的筛选、轮询、标注与设置交互由独立 ES modules 管理。

## 目录和依赖

```text
frontend/
  src/
    app/                  页面注册、组件挂载、侧栏、主题
    pages/                按页面加载的业务入口
    features/             任务、模型、报告、设置和权限
    components/ui/        基础 Vue 控件与 DOM 适配器
    api/                  同源请求、会话与模型接口
    styles/               语义变量、公共控件与页面布局
  scripts/build.mjs      构建并清理过期哈希资源
  tests/unit/            组件、请求与状态验证
  tests/e2e/             浏览器业务流程验证
app/web/
  frontend.py             manifest 资源解析与任务展示协议
  templates/components/   共享任务表单、列表和提供商弹窗
  static/frontend/        manifest 与生产资源
```

页面引用业务组件和基础控件，业务请求统一经过 `api/client.ts`。接口地址由服务端生成，支持应用路径前缀。侧栏版本由 Flask 读取根目录 `pyproject.toml` 中的 `project.version`，每个 Web 进程缓存一次。升版后重启服务即可显示新版本。导航从服务端按权限输出的链接读取，前端保留其地址、标题和当前页面状态；服务端对每次操作继续执行授权校验。

`TaskComposer` 从服务端原生表单读取上传字段、模型、方案目录、检查项、检查轮数和提交令牌，并保留挂载前的文件与选择。五类任务的用户端和管理端共用表单及列表组件，管理列表按权限补充归属信息和操作入口。

`ModelEditor` 在打开提供商弹窗时挂载。`ProviderFields` 按清单渲染五种字段，`ModelPicker` 按真实 ID 搜索和选择，`configuration.ts` 处理模型去重、能力说明和增量合并。`connection.ts` 将公开配置与新凭据分开发送。`draft.ts` 关联验证、拉取、预热和测试，切换类型、修改连接和关闭时撤销草稿。行内请求使用稳定行标识和输入快照。表单保存失败时保留输入，密码框以空值初始化。点击眼睛时按需读取单个已保存字段，明文在无表单名称的只读框中显示。收起、关闭弹窗或切换连接时清除预览并取消读取。扩展接入只需部署并启用符合 [v1 契约](model-providers.md) 的包。

`UserDomainEditor` 与 `UserDomainBulkEditor` 共用 `UserDomainDialog` 编辑领域标签，复用公共弹窗和同源请求。`UserDomainSelection` 管理本页多选与全选；筛选器和各行编辑器共享领域目录与保存结果，批量更新后可继续单人编辑。标签保存与权限自动保存分别提交，保存失败保留选择和草稿。

列表和报告保持服务端片段协议。`features/tasks/list.js` 管理筛选、分页、历史与增量刷新；`features/reports` 管理条目复核、详情轮询和模型输出。五类检查报告共用 `_report_table.html` 展示表格和初审控件，图片使用精简结论列，视频保留时间点和关键帧证据，独立终审页由 `final_review.html` 筛选并展示初审不认可的条目；`data-task-detail` 与 `data-report-audit` 共用报告模块入口。初审与终审共用条目版本，保存时锁定当前条目的审核控件。表格初审更新保存状态和报告统计；审核条目通过服务端片段更新初审、终审、历史及进度。独立终审页仅展示初审不认可的条目，并将其计入终审进度。初审结论、原因、说明和审核人信息只读展示，保存终审后的片段更新保持只读；初审编辑在检查报告页完成。重新进入终审页时按最新初审结论筛选，无剩余条目时显示无需终审提示。审核历史持续保留在报告导出中。终审说明草稿和进行中的保存会阻止轮询替换，保存失败保留终审输入。共享事件通过明确模块导入或 DOM 事件交接。

## 开发与构建

使用 Node.js 24、npm 11 和项目的 uv 环境。在仓库根目录执行：

```bash
npm --prefix frontend ci
npm --prefix frontend run build
uv run python run.py
```

Windows PowerShell 7 可使用 `npm.cmd` 调用相同命令。生产资源随源码提交，运行 Python 服务需要同一版本的 manifest 和全部资源；运行时无需 Node.js。

持续开发可执行 `npm --prefix frontend run dev`，Vite 监听源文件并写入构建目录；通过 Flask 的实际页面访问，刷新页面读取最新资源。Python 注册和模板代码变化后重启服务。构建入口使用相对资源路径，Flask 通过 `url_for` 应用部署前缀。

构建脚本保留当前 manifest 中的入口、动态分块与样式，仅清理固定构建目录中的过期哈希文件。`src/report-export.ts` 同时生成离线报告专用的独立脚本和样式，导出的 HTML 内嵌这两项资源，直接打开文件即可查看与调整列宽。`node_modules`、测试结果和缓存不参与提交。

浏览器可在私有缓存中复用 `frontend/assets/` 下带内容哈希的 JavaScript 和 CSS，最长一年。重新构建后，页面通过清单引用新的文件名。模型类型和用户配置由页面实时提供，携带用户资料的响应使用 `no-store`。

## 主题与交互

使用指南的目录、访问权限和配图由 `app/web/guide.py` 管理。每章正文保存在 `app/web/guide/<章节名>.md`，按三级标题组织，截图使用示例数据，放在 `app/web/static/guide/`。完整页面和右侧操作说明共用 `_guide_article.html`。正文区域宽度达到 1100 像素时，图文指南并排显示步骤和示例图，纯文字指南按章节分栏。目录保持在可见区域，章节操作位于正文顶部。在任务创建页和报告页，`GuideDrawer.vue` 通过当前工作区的指南地址按需加载章节，关闭时取消在途请求，挂载点位于局部刷新区域之外。

单文档报告通过 `features/reports/SourceReview.vue` 提供原文核实侧栏，复用 `UiDialog` 的右侧布局。点击“查看原文”后按需读取匹配片段，多处匹配或部分摘录由用户选择候选；PDF 原页另行按需加载。侧栏挂载在轮询片段之外，页面更新保持当前核实内容。关闭侧栏、切换条目及切换候选时取消对应请求，过期响应独立丢弃；页面图片通过受权限控制的请求读取，并在关闭时释放临时地址。正文与高亮使用 Vue 文本插值显示。

桌面工作台最小宽度为 1024 像素。固定侧栏由 `app/sidebar.ts` 管理，展开时默认 212 像素，可在 180 至 360 像素间调整，并按窗口宽度为工作区保留空间。拖至 144 像素以下时收为 72 像素图标栏。收起状态与展开宽度分别保存在浏览器中，窗口变窄时临时限制宽度。拖动中按 Escape 取消，双击分隔线恢复默认宽度。聚焦分隔线后，左右方向键调整宽度，按住 Shift 增大步长，Enter 切换收起与展开，Home 收起，End 调到可用最大宽度。

展开时头像、用户身份、主题切换和管理账号退出共用底栏。折叠时保留主题和当前可用操作。默认浅色，手动选择的深浅主题通过 `localStorage.theme` 保存并优先使用；浏览器存储不可用时使用浅色。配置凭据只保留在表单与当前组件状态中。

基础控件使用 `styles/tokens.css` 中的语义颜色、间距和焦点变量。表格在自身容器内横向滚动，文件选择支持累加、去重、移除和数量限制。弹窗通过原生 dialog 提供焦点约束、Escape 关闭和焦点恢复。

报告表格在桌面端按容器宽度分配列宽，初审控件与正文同时显示。条目序号保持可见，有轮次或重复组信息时显示“来源”入口，默认折叠详情；展开时列宽保持稳定。在线页面与离线 HTML 共用状态、统计、条目和已忽略误报模板。拖动列分隔线或聚焦后按左右方向键调整列宽，双击分隔线或按 Enter 恢复整表默认列宽。审核和操作列保留最小宽度，超宽内容在表格内横向滚动。多个条目同时保存时，逐条更新操作结果，汇总和终审进度只采用最近的审核记录版本。

`features/reports/filters.ts` 按条目已保存的确认状态筛选在线报告，筛选值保存在当前地址的 `report_acceptance` 参数中。初审保存和报告片段更新后重新应用筛选，显示匹配数量及各检查项的空结果提示；原条目编号、全报告统计和导出范围保持完整。跨检查项概览链接指向被筛选隐藏的条目时，自动切换为全部条目并定位。

新页面在 `frontend/src/app/pages.ts` 注册匹配标记与异步入口。新增 Vue 控件在 `components/ui/index.ts` 导出，业务组件放入对应 `features` 目录。SSR 片段控制器使用模块导入共享能力。用户输入作为组件 props、文本或原生字段传递；Vue 模板来自仓库源码。

## 验证

```bash
npm --prefix frontend run lint
npm --prefix frontend run typecheck
npm --prefix frontend run test:unit
npm --prefix frontend run build
npm --prefix frontend run test:e2e
node --test tests/*.js
uv run python -m unittest tests.test_routes tests.test_user_domains tests.test_permissions tests.test_cookie_session_routes tests.test_config tests.test_architecture tests.test_frontend
```

浏览器验证使用本机 Chrome 和 `frontend/tests/server.py` 提供的隔离工作区，内置模型测试按场景拦截请求，扩展测试通过本机 HTTPS 模拟服务验证认证、目录和流式响应。测试服务监听 `127.0.0.1:8768`，端口用于测试配置；实际工具的监听地址与端口由本地 `config.yaml` 控制。截图与 trace 默认按运行标识分开保存到根目录的 `tmp/frontend-test-results/`。使用 `DOCUMENTCHECK_TEST_DIR` 可指定 `tmp/` 内的任务子目录。组件测试覆盖文件合并、模型配置边界、草稿关联、请求取消、同源限制及用户资料版本；浏览器测试覆盖任务提交、筛选保留草稿、模型保存、报告标注、规则分页、权限、主题、侧栏导航与 HTML 报告离线使用。

## 任务创建与记录

`components/tasks/form.html` 提供五类检查共用的表单，各入口声明文件、数量和检查项说明。`TaskComposer` 保留初始输入，优先采用链接指定的方案。文件选择器按扩展名筛选、合并并显示有效文件，提交时校验各栏合计大小。单文档检查项可折叠查看，隐藏字段随方案完整提交。选择状态时即时筛选，关键词通过回车或“筛选”按钮提交。清空筛选、翻页与手动刷新保留草稿。勾选后显示选中数量、批量操作和取消选择入口，取消选择后焦点回到全选框。

`styles/composer.css` 和 `styles/task-records.css` 按桌面工作区组织上传表单、任务统计和任务表格。单文档检查在文件字段旁提示上传限额，选中文件后保留拖放区，下方显示文件名、扩展名和大小。检查方案旁的问号提供方案说明。表格支持列宽拖动、键盘调整和容器内横向滚动。任务操作列固定“查看”和“更多操作”的位置，手动调整列宽和局部刷新时保留最小宽度。布局回归覆盖 1024、1280、1440、1920 和 2560 像素宽的桌面窗口。

`components/tasks/actions.html` 按权限、任务状态和文件可用性渲染操作。菜单由 `components/ui/action-menu.ts` 统一管理，支持上下方向键、Home、End、Tab 和 Escape。删除确认显示目标文件名，取消时焦点回到菜单按钮。选择列表使用原生 `select`，支持 `base-select` 的浏览器通过 `styles/menus.css` 与操作菜单共用主题，其他浏览器使用系统选项列表。键盘操作通过 `:focus-visible` 显示焦点。列表在菜单展开、确认操作和键盘操作期间暂缓轮询。

## 检查方案页面

`admin_rules.html` 提供“检查方案”和“检查项池”两个页签。方案页通过下拉框切换方案，在可搜索的检查项列表中勾选组合，保存名称、说明和启停状态。下方误报规则区域向超级管理员展示五类功能，向公共规则管理用户展示当前单文档方案的规则；单文档按所选方案隔离，其他功能使用默认范围。池页集中编辑检查项及提示词。`admin_settings.html` 展示其他四类检查项、误报规则及运行参数；两页复用 `_settings_check_items.html` 和 `_settings_report_suppression.html`，各自只传入本页管理范围的数据。误报规则通过原生 GET 表单组合筛选检查功能、关键词和状态，分页与管理操作保留条件。`frontend/tests/e2e/suppression-rules.spec.ts` 验证五类功能筛选、分页、启停回跳及桌面深色主题。

单文档原生表单通过 `_task_profile_picker.html` 提供方案选择及 JSON 目录，目录包含配置的可用检查项名称和说明。`TaskComposer` 切换方案后全选配置项，`UiCheckPicker` 以只读复选框展示并通过隐藏字段完整提交。原生表单挂载时仅从复选框读取检查项，检查项隐藏字段由组件维护，避免重复值。切换方案保留文件和模型，浏览器记住最近选择。其他检查页面使用可编辑的系统检查项选择器。后端校验方案启用状态、检查方式和提交集合与方案配置一致。

`frontend/tests/e2e/check-profiles.spec.ts` 覆盖方案组合保存、搜索、切换、只读提交、文件保留、快照展示和池中提示词编辑，以及其他检查页面和系统设置页签。检查方案和检查项池验证桌面布局、深色主题、排序冲突和键盘调整。

`_check_item_content.html` 提供提示词与 Skill 包编辑区域。检查方式切换同步输入框的可见性、启用状态和必填校验，Skill 检查内容通过只读预览展示。创建和编辑使用 multipart 表单；新增片段插入后初始化相同的字段规则，新增表单重置后恢复提示词方式。`frontend/tests/e2e/skill-packages.spec.ts` 验证上传、预览、下载、替换包版本、方案勾选和提交，并检查编辑区的控件布局。
