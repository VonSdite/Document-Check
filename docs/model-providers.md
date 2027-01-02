# 模型提供商扩展

应用按 `provider_type` 选择提供商。内置 `openai` 始终可用。v1 支持最终返回 OpenAI Chat Completions 兼容流的服务，认证、授权目录、路径和请求参数可由扩展适配。提供商名称、模型别名和地址仅作为数据使用。

## 管理员部署

1. 审查扩展源码及依赖。Python 入口在 Web 和任务进程内以服务账号权限执行，有权访问传入的凭据和模型输入。仅由管理员部署可信代码。宿主保留进程权限，隔离范围是不同包的模块名和不同用户的认证状态。
2. 将包完整放到运行根目录的 `extensions/model_providers/<id>/`。使用普通目录和普通文件。入口模块与 `plugin.yaml` 同级，包内使用相对导入。部署方负责准备依赖，启动过程只加载启用列表。两个演示包只需要项目锁定依赖。
3. 在本地 `config.yaml` 合并以下设置。默认启用列表为 `[]`，仅接受 ID。主密钥默认由 Web 自动生成。

```yaml
extensions:
  model_providers:
    enabled: [demo_account, demo_workspace]
model_credentials:
  allow_ip_credentials: false
```

4. 重启所有 Web、调度和任务进程。打开“模型管理 → 添加提供商”，确认类型可选。只有内置类型时选择框隐藏。包导入或校验失败时，在 console 的“模型管理”或 `instance/logs/app.log` 中按 ID 查找原因，其他提供商独立运行。
5. 停用时从列表移除 ID，重启后可保留或移走该包。启用或替换时使用相同 ID 和兼容的配置版本，并重新启动。配置和报告保留，失效类型从新任务选项中隐藏。已排队任务和重试明确提示恢复扩展。删除提供商会删除其模型、凭据和认证缓存，并使原任务绑定失效。

### 凭据、身份和备份

使用稳定的 `cookie_session` 登录身份。模型管理、验证和推理均以当前 `owner_subject` 为边界，console 也使用当前主体。共用出口、动态地址和未正确配置的代理可能使多人共用一个 IP 身份。仅在地址稳定且独享的部署中显式设置 `model_credentials.allow_ip_credentials: true`。

关闭 IP 凭据保存并重启后，IP 身份下已加密的个人凭据暂停使用，原绑定保留。恢复授权或迁移到稳定登录身份后可继续使用。无凭据的服务仍可使用，IP 身份在任务中产生的认证缓存仅在当次调用内有效。

默认由 Web 首次启动时生成独立的 32 字节随机主密钥，以 URL 安全 Base64 编码保存到 `instance/model_credentials.key`。如需外部管理，在首次启动前提供同格式的密钥，保留结尾的 `=`。所有进程优先使用非空的环境变量 `DOCUMENTCHECK_MODEL_KEY`，其余情况读取本地密钥文件。使用外部密钥时由部署方保管原值。主密钥须独立于应用 `secret_key`。

Web 在数据库写事务中核对密钥，首次登记前用已有密文验证密钥。数据库仅登记主密钥的 SHA-256 指纹。自动生成仅限没有指定密钥、没有密钥文件且数据库没有指纹、加密凭据或加密缓存时。任务进程只读取与数据库指纹匹配的密钥。凭据主密钥和身份策略就绪后，Web 将已有内置 API Key 纳入加密绑定。

**备份与恢复**　停止服务，配套备份 `instance/document_check.sqlite3` 与主密钥，分开存放。密钥文件仅授予服务账号和备份人员访问权限，Windows 部署请核对目录和文件的访问控制。恢复时先放回原数据库和匹配的主密钥，再启动全部进程。密钥缺失、损坏或不匹配时，查看 `instance/logs/app.log`，检查密钥来源和文件权限。系统会保留原数据、暂停相关凭据的读写，仍可使用无凭据的服务。原密钥及其备份均丢失时，无法恢复已加密的凭据。

- `user_model_providers` 存类型、公开配置、配置版本、凭据绑定及连接摘要。按账号延后解析地址时 `api_base` 可为空。`user_model_configs` 保存模型 ID、思考设置和已知能力。
- `model_credentials` 按用户、提供商实例、类型、随机绑定 ID 和版本读取。凭据与认证缓存分别用 AES-256-GCM 加密，使用独立随机数。缓存按主体隔离，刷新使用 `instance/model-auth/` 中的进程锁，在锁内再次检查有效期。归属迁移同步更新记录并清空认证缓存。
- 新任务只保存公开配置快照、类型、版本、原绑定及模型参数，`tasks.api_key` 留空。更新同一账号密码保留绑定、递增版本并清空认证缓存。修改账号或其他公开连接参数时重新绑定，需显式输入新凭据。执行和重试核对原用户与绑定，原任务可使用同一绑定的新凭据。
- 用户可在编辑页按字段查看自己保存的密码和 API Key。动态令牌和原始认证响应仅用于认证和模型请求。地址、模型 ID、普通字段、显示名和错误提示均视为公开内容。凭据放在 `secret` 字段，动态令牌放在 `ctx.cache`。向用户传输密码的 Web 入口也应部署 HTTPS。

### 离线演示

在独立测试副本的项目根目录用 PowerShell 7 执行。首次安装时目标包目录应为空缺，已部署的用户包由管理员单独管理。

```powershell
uv sync --locked
$root = Join-Path (Get-Location) 'extensions/model_providers'
[void][IO.Directory]::CreateDirectory($root)
foreach ($id in 'demo_account', 'demo_workspace') {
    $target = Join-Path $root $id
    if (Test-Path -LiteralPath $target) { throw "请检查已有目录 $target" }
    Copy-Item -LiteralPath "tests/fixtures/model_providers/$id" -Destination $target -Recurse
}
uv run python tests/fixtures/provider_server.py
```

保留此终端。模拟服务仅监听 `127.0.0.1`，默认端口 `9347`，可用 `--port` 指定其他端口。脚本在项目 `tmp/` 下创建临时证书，退出时清理。开启证书校验时，每次重新启动演示服务后使用终端新显示的证书路径。

在测试副本配置两个 ID，按上节设置身份策略。单机演示使用独享的回环 IP 时，可在该测试副本显式开启 IP 凭据保存。默认关闭证书校验时，只需在第二个终端设置 `DOCUMENTCHECK_DEMO_ORIGIN` 并启动主程序。如需验证演示证书，可按下方示例配置出站网络，让 Requests 使用当前进程的 CA 文件。

```yaml
network:
  proxy_mode: system
  ssl_verify: true
```

在第二个 PowerShell 终端从同一项目启动主程序，证书路径使用模拟服务输出的绝对路径。以下环境变量限用于此演示进程。

```powershell
$env:DOCUMENTCHECK_DEMO_ORIGIN = 'https://127.0.0.1:9347'
$env:REQUESTS_CA_BUNDLE = Read-Host '输入演示证书路径'
$env:NO_PROXY = '127.0.0.1,localhost'
uv run python run.py
```

| 演示入口 | 操作与预期结果 |
| --- | --- |
| [示例账号服务](../tests/fixtures/model_providers/demo_account) | 填 `alice`、虚构密码和区域。验证后拉取 `vision-a`、`vision-b`、`text-only`。目录展开路由、过滤未授权 ID 并去重。勾选后增量加入，可另填手工模型、逐行测试、保存并创建任务。 |
| 账号场景 | 密码 `wrong` 触发凭据错误。账号 `empty` 返回空目录，`offline` 模拟目录失败，`slow` 可验证切换类型或关闭弹窗时撤销。使用虚构账号和密码。 |
| 手工模型场景 | `manual-extra` 返回正文，`forbidden` 无权限，`busy` 限流，`missing` 模型不存在，`blank` 缺少正文。 |
| 认证失败场景 | `bad-login` 通过流式响应返回凭据错误。`expire-once` 和 `token-expired` 分别通过 HTTP 状态码和流式消息提示首次过期，刷新后成功。`expired` 持续过期，`partial-expired` 在输出后过期。 |
| [示例工作区](../tests/fixtures/model_providers/demo_workspace) | 输入工作区、1 至 9 的优先级、紧凑输出开关。从目录选择 `workspace-vision`，可独立预热和测试。该类型只接受目录模型。 |
| 内置 OpenAI 兼容 | 以演示地址作为服务根地址，拉取或手填 `compatible`，测试并保存。清空启用列表后可单独验证。 |

两个包按目录独立复制。仅启用其中一个时，另一个包可保留原位。添加第二个包只需安装、更新本地列表和重启，前端资源、主程序源码和数据库列保持一致。

## 随包使用指南

将可选的 `guide.md` 放在 `plugin.yaml` 同级，按 UTF-8、LF 保存，大小上限为 256 KiB。将截图放在包内的 `images/` 目录。参考[示例账号服务指南](../tests/fixtures/model_providers/demo_account/guide.md)。

```text
extensions/model_providers/sample/
├── plugin.yaml
├── provider.py
├── guide.md
└── images/
    └── connection.png
```

指南标题取自清单的 `name`。以下示例在正文中插入连接设置截图。

```markdown
### 连接服务

1. 在 **提供商类型** 中选择本服务。
2. 输入账号、密码并选择区域，点击 **验证账号**。

![连接设置](images/connection.png)
```

- 正文支持 Markdown 标题、列表、代码、表格和 HTTP、HTTPS 链接。原始 HTML 按文本显示。指南面向所有模型管理用户，请使用虚构账号和脱敏截图。
- 图片使用 `images/文件名` 或 `./images/文件名`，支持 PNG、JPEG、WebP 和 GIF。文件名可用中英文、数字、下划线、短横线和点，首字符用字母、汉字或数字。页面只提供当前正文引用的本包图片，其他图片显示替代文字。
- 部署后重启服务。加载成功且有有效正文的插件按启用顺序列在 **使用指南 → 模型提供商** 下。添加或编辑提供商时，类型旁的 **使用说明** 在新标签页打开对应章节，表单保留输入。
- 缺少指南、正文为空或文件编码无效时，插件仍可独立使用。停用插件并重启后，目录项、表单入口、章节和图片一并停用。

## v1 接口

[类型定义与默认实现](../app/models/providers/contracts.py) 的稳定导入路径是 `app.models.providers.contracts`。入口是无参构造的无状态同步对象，每个注册表持有一个实例。多个请求可能并发调用它，所有用户信息通过当次上下文传递。

### 最小可运行包

以下包可直接连接上面的本地模拟服务。建立 `extensions/model_providers/sample/plugin.yaml` 并写入清单。

```yaml
id: sample
name: 本地流式示例
version: "1.0.0"
api_version: 1
config_version: 1
entrypoint: "provider:Provider"
capabilities:
  manual_models: true
  test_model: true
fields: []
```

同目录 `provider.py` 使用宿主提供的流式请求。启用 `sample` 后，手填 `compatible` 即可测试。

```python
import os

from app.models.providers.contracts import BaseProvider, ModelRequest, ProviderContext


class Provider(BaseProvider):
    def resolve_endpoint(self, ctx: ProviderContext) -> str:
        origin = os.getenv("DOCUMENTCHECK_DEMO_ORIGIN", "https://127.0.0.1:9347")
        return f"{origin}/v1/chat/completions"

    def prepare_request(
        self, ctx: ProviderContext, request: ModelRequest
    ) -> ModelRequest:
        return ModelRequest(request.endpoint, dict(request.headers), dict(request.body))
```

### 清单与能力

清单为 UTF-8 安全 YAML，最大 64 KiB，使用唯一键。宿主先验证目录、清单和入口文件，再导入模块并校验无参构造与方法签名。链接、重解析点、路径越界、重复 ID、同名字段和依赖导入失败均隔离到相应包。

| 键 | 规则 |
| --- | --- |
| `id` | 与目录名和启用列表精确一致。正则 `[a-z][a-z0-9_]{0,63}`。保留 `openai`、`builtin`、`default` 和 Windows 设备名。 |
| `name`、`version` | 显示名称和插件发行版本，如 `"1.0.0"`。 |
| `api_version` | 宿主接口版本，当前为整数 `1`。 |
| `config_version` | 1 至 2147483647 的整数。配置及任务快照使用此版本，加载时须与包匹配。兼容升级保持配置版本。 |
| `entrypoint` | `模块名:类名`。模块和类名均以英文字母开头，仅含英文字母、数字或下划线。 |
| `fields` | 最多 64 项，默认空。字段声明见下表。 |
| `capabilities` | 布尔映射，省略的能力均为 `false`。至少提供一种模型录入方式供用户使用。 |

每个字段有 `name`、`label` 和 `type`，可附 `description`、`required` 和非保密的 `default`。字段名与 ID 同格式，保留 `constructor`、`prototype`。`required` 默认 `false`。宿主将普通字段写入 `config`，保密字段写入 `secrets`，验证字段位置、类型、枚举及范围，拒绝未声明字段。

文本、密码、数字字段和下拉框可用 `placeholder` 设置占位提示，内容为 1 至 256 个字符的非空公开文本。未声明时显示“请输入”加字段标签。下拉框用该提示作为空选项。提示只用于展示，表单提交使用实际填写的值。

```yaml
fields:
  - {name: account, label: 账号, type: text, placeholder: 请输入工作账号}
  - {name: password, label: 密码, type: secret}
```

| `type` | 值和约束 |
| --- | --- |
| `text` | 字符串，去除首尾空白。可设 `min_length`、`max_length`，范围 0 至 16384。 |
| `secret` | 保密字符串，可设长度范围，由用户显式输入，禁止默认值。编辑时留空表示在原连接上沿用已保存内容。 |
| `select` | `options` 为 1 至 256 个互异的非空字符串。 |
| `number` | 有限数值，绝对值小于 2 的 53 次方。`min`、`max` 均含边界。 |
| `boolean` | 布尔值，`false` 为有效值。 |

`verify_account`、`fetch_models`、`warmup_model` 需提供对应方法。`manual_models` 允许手填，关闭时由服务端核验目录签发的选择或当前连接已有的模型。`test_model` 使用正式请求适配和通用流解析。`reasoning_effort`、`disable_thinking` 分别控制思考强度和强制关闭思考。页面接收 ID、名称、字段、能力和可选的指南链接，服务端独立校验每个动作。

### 方法和默认行为

方法接收 `ctx: ProviderContext`。调用时宿主传入新的请求副本，适配器可直接修改该副本。方法应返回下列类型或抛出 `ProviderError`。

| 方法签名（省略 `self`） | 行为 |
| --- | --- |
| `validate_config(ctx) -> dict` | 只做本地校验，返回规范化公开配置。默认复制 `ctx.config`。用 `ProviderError(ErrorCode.CONFIG, "请检查区域。", field="region")` 定位字段。保存时网络服务关闭。 |
| `verify_account(ctx) -> AccountStatus` | 可选。仅验证账号，成功可返回 `AccountStatus("a***")`。独立验证不发送推理请求。 |
| `fetch_models(ctx) -> list[ModelInfo]` | 可选。按账号授权展开路由、过滤并按真实 ID 去重。空目录返回 `[]`。 |
| `resolve_endpoint(ctx) -> str` | 必需。解析可信推理 URL。地址需认证后确定时，保存阶段返回空字符串。发送阶段提供完整地址。 |
| `prepare_request(ctx, request: ModelRequest) -> ModelRequest` | 必需。按当前凭据、路由和配置生成新请求描述。保留兼容流，宿主负责实际发送及解析。 |
| `classify_error(ctx, error: UpstreamError) -> ProviderError \| None` | 可选。输入含 `status_code`、`code`、`message`、`body`，仅用于识别错误。默认返回 `None` 交给通用分类。使用固定安全文案，屏蔽上游原文和请求头。 |
| `refresh_auth(ctx) -> float` | 可选。用 `ctx.http` 认证，向 `ctx.cache` 写入授权数据，返回未来有效期的 Unix 秒数。由 `ctx.ensure_auth()` 协调调用，在刷新期间直接使用 HTTP 和缓存。 |
| `warmup_model(ctx, model_id: str) -> None` | 可选。上游提供唤醒接口时独立执行，成功正常返回。实例部署由上游管理。 |

`BaseProvider` 为本地校验和错误分类提供默认实现。未实现的验证、目录、刷新和预热方法返回不支持操作错误。按需认证的包应在目录、地址解析或发送前调用 `ctx.ensure_auth()`，直接读取密钥的包可使用 `ctx.secret(name)`。

**上下文**

- `provider_type`、`owner_subject`、`provider_id`、`draft_id` 和 `config_version` 描述当前归属、已存记录或草稿。新建时 `provider_id` 为空，已存任务调用的 `draft_id` 为空。`config` 是当前公开配置的只读映射。
- `model_id` 在非模型操作中可为空，`action` 区分 `save`、`verify_account`、`fetch_models`、`test_model`、`warmup_model`、`inference` 和 `rule_analysis`。`retry_count` 从 0 开始。耗时操作检查 `cancel_event`，它可能为空。用户取消优先结束当前调用。
- `ctx.secret(name) -> str` 只读取当前连接的凭据，缺失时为空串。`ctx.cache.get(key, default=None)`、`set(key, value, *, expires_at)` 和 `delete(key)` 管理可序列化的 JSON 值。有效期为 Unix 秒，单个绑定的缓存总大小上限为 256 KiB。`ctx.ensure_auth() -> float` 返回当前认证有效期。
- `ctx.http.request(method, url, *, headers=None, json=None, data=None) -> HttpResponse` 允许大写 GET、POST、PUT、PATCH、DELETE。成功结果含 `status_code`、`body: bytes`、`headers`，可用 `.json()` 解码。响应上限 8 MiB，HTTP 300 及以上进入错误分类。使用宿主代理、并发、连接池、超时与取消机制，禁止跟随重定向。模型认证和推理均支持 HTTP 和 HTTPS。HTTPS 证书校验遵循全局 `network.ssl_verify` 设置，默认关闭。HTTP 会明文传输凭据和模型输入。
- `ctx.log(event)` 只记录宿主认可的事件名 `auth_started`、`auth_ready`、`catalog_ready`、`request_ready`、`warmup_ready`。日志内容使用类型、动作和事件名。插件保持无状态，账号、令牌、网络会话和数据库连接由当前上下文管理。

**模型与请求**

`ModelInfo(id, display_name=None, context_tokens=None, input_tokens=None, output_tokens=None, supports_images=None, reasoning_efforts=None, disable_thinking=None)` 中只有 `id` 必填，长度 1 至 512。Token 数是正整数。缺省能力表示未知，模型可收窄提供商能力。`supports_images=False` 限制图片和视频提交。思考强度可选 `low`、`medium`、`high`、`xhigh`、`max`，空列表表示只允许“不设置”。`disable_thinking=False` 表示禁止强制关闭思考。

`ModelRequest(endpoint: str, headers: dict[str, str], body: dict, stream: bool = True)` 已含通用消息、思考设置和流选项。插件返回完整 URL、头和 JSON 请求体。每次重试从当前通用请求重新构建，私有参数只叠加一次。宿主处理 SSE、增量输出、活动状态、纯思考保护、有效正文校验和请求总预算。

**错误和重发**

`ProviderError(code, message="", *, field="", refresh=False, retryable=False, status_code=None)` 使用 `ErrorCode` 枚举。省略文案沿用宿主提示。明确的认证过期可返回 `ProviderError(ErrorCode.EXPIRED, refresh=True)`。同一调用在尚无输出时最多刷新并重发一次，计入最多 3 次的推理尝试预算。403、密码错误、输出后过期和刷新失败直接停止。认证失败最终由任务共享状态停止同一任务的后续模型请求。

| 错误码 | 提示与处理 |
| --- | --- |
| `invalid_config` | 核对字段、服务地址、凭据主密钥和身份策略。 |
| `auth_expired` | 授权过期，按刷新规则处理或重新验证账号。 |
| `invalid_credentials` | 核对密码或密钥。 |
| `permission_denied` | 核对账号的模型授权。 |
| `model_not_found` | 核对真实 ID 和服务路径。 |
| `rate_limited` | 稍后重试或降低并发。 |
| `network_timeout`、`network_error` | 检查时限、代理、地址和证书链。 |
| `protocol_error` | 核对接口版本、响应结构、流格式和正文。 |
| `provider_unavailable`、`config_incompatible` | 恢复匹配的包、启用 ID 并重启。 |
| `binding_invalid` | 核对原密钥和绑定，账号变更后重新提交任务。 |
| `unsupported_action` | 选择提供商和模型支持的动作。 |
| `canceled` | 草稿失效或用户撤销，按当前输入重新操作。 |

## Web 接口

用户入口 `GET/POST /models` 和管理员入口 `GET/POST <admin_url>/models` 使用同一表单及当前用户。部署子路径由页面产生的 URL 保留。保存请求提交表单，`config`、`secrets` 和 `model_configs` 分别为 JSON 字符串，另含 `name`、`request_timeout` 和 `max_input_chars`。保存后，当前用户可在新任务中选择配置可用的模型。编辑提交 `provider_id` 及页面的 `revision`。删除提交 `action=delete` 和 `provider_id`。声明 `Accept: application/json` 时返回 JSON，普通表单提交后跳转。

查看单个凭据使用同源 `POST /models/reveal`，请求头设为 `X-Requested-With: fetch`，JSON 提交 `provider_id`、`revision` 和 `field`。服务端核对当前身份、凭据访问策略、记录版本和清单中的 `secret` 字段。成功响应包含 `ok` 和该字段的明文 `value`，并设置 `Cache-Control: no-store`。

探测使用同源 POST JSON。公共字段为 `provider_type`、可选的 `provider_id`、`revision`、`draft_id`、`config`、`secrets`、`request_timeout`。`config` 和 `secrets` 是对象，仅发送新填凭据。新建缺省类型为 `openai`，支持内置类型的顶层 `api_base` 和 `api_key`。用户归属由服务端解析。

| 路径 | 请求与响应 |
| --- | --- |
| `/models/verify` | 验证当前草稿，成功返回 `ok` 和 `message`。 |
| `/models/fetch` | 返回 `fetched_models` 字符串列表和 `fetched_count`。新协议另含 `model_details`，每项为模型 ID、能力及扩展目录证明 `catalog_proof`。 |
| `/models/test` | 另传 `model_name`、`reasoning_effort` 和 `force_disable_thinking`。扩展发送最小真实流式请求，有有效正文才算成功。 |
| `/models/warmup` | 传入目标 `model_name` 和选中项信息，按清单校验能力并执行预热。 |
| `/models/cancel` | 提交 `draft_id`，撤销当前用户的草稿。 |

选中扩展目录项时，使用 `id` 作为 `model_name`，将 `catalog_proof` 原样带回，其余能力字段组成 `capabilities`。测试、预热和表单中的模型行都使用该结构。目录证明绑定当前用户、连接和模型能力。修改连接或更换应用 `secret_key` 后，未保存的目录项需重新拉取。已保存记录可按原绑定继续使用。手工行只需 `model_name`。探测可返回 `elapsed_ms`。失败响应含 `ok: false`、`error`、`code`，可附 `field`。探测名额耗尽返回 HTTP 429。

草稿 ID 使用 16 至 96 位字母、数字、下划线或短横线，页面生成 128 位随机值。首次请求起有效期 5 分钟，绑定当前用户、原记录版本、类型和连接内容。SQLite 仅共享带密钥的指纹、期限、归属及验证和撤销状态，草稿认证缓存留在 Web 进程内存。切换连接或关闭表单时撤销请求，过期后按当前输入重新认证。保存只写入本次提交的配置与凭据。

## Windows 主程序升级

将 `download.cmd` 放到安装目录的上一级，先停服务，再用 PowerShell 7 环境双击运行。基准是脚本所在目录，安装根目录固定为其子目录 `Document-Check-master`。脚本在安装目录外建立独立暂存目录，验证 ZIP 唯一项目根、路径和必要文件 `run.py`、`pyproject.toml`、`uv.lock`、`app/bootstrap/factory.py`，校验解压长度和 CRC。主程序展开大小上限为 2 GiB。

合并时按 Windows 大小写规则跳过安装根目录的整个 `extensions` 和本地数据，逐文件更新其余主程序。扩展原地保留，包括隐藏文件、空目录、未识别的包和用户配置。同名普通文件或重解析点会提示人工检查。下载或校验失败时安装内容保持原样。合并出错时，提示已写入的主程序文件数，修复故障后重新执行。脚本只清理本次暂存目录。成功返回 0，失败返回非零。

本地 ZIP 也使用相同校验与合并流程。以下命令在单独的测试安装目录的上一级执行，使用受信任的项目归档。

```powershell
$env:DOCUMENTCHECK_UPDATE_ZIP = (Resolve-Path -LiteralPath '.\Document-Check-master.zip').Path
$env:DOCUMENTCHECK_UPDATE_NO_PAUSE = '1'
try {
    .\download.cmd
    if ($LASTEXITCODE) { throw '更新失败，请检查脚本提示' }
} finally {
    Remove-Item Env:DOCUMENTCHECK_UPDATE_ZIP, Env:DOCUMENTCHECK_UPDATE_NO_PAUSE
}
```

更新成功后进入安装目录，根据虚拟环境选择一种同步方式。

- 已另装扩展依赖时，用 `uv sync --locked --inexact` 保留与锁定依赖兼容的额外包，再用 `uv pip check` 核对依赖。
- 只使用项目依赖时，执行 `uv sync --locked`。两个演示包只使用标准库和项目锁定依赖。

同步完成后执行 `uv run python run.py`。扩展由管理员单独升级。

## 离线验收

预先准备锁定的 Python 依赖、Node.js 24、前端依赖、本机 Chrome、FFmpeg 和 FFprobe。下载保护用例使用 Windows 与 PowerShell 7。测试从仓库根目录运行，在独立临时目录复制插件、生成本地 HTTPS 证书及 ZIP。模型测试访问回环模拟服务，安装测试在临时目录执行正式脚本。

```powershell
$work = Join-Path (Get-Location) 'tmp/provider-tests'
[void][IO.Directory]::CreateDirectory($work)
$env:TEMP = $env:TMP = $env:TMPDIR = $env:DOCUMENTCHECK_TEST_DIR = $work
$env:UV_NO_SYNC = '1'
$env:PYTHONDONTWRITEBYTECODE = '1'
uv lock --check
uv run --no-sync ruff format --check .
uv run --no-sync ruff check .
uv run --no-sync python -m unittest tests.test_provider_registry tests.test_provider_integration tests.test_rule_analysis
uv run --no-sync python -m unittest tests.test_download
uv run --no-sync python -m unittest discover -s tests
npm.cmd --prefix frontend run lint
npm.cmd --prefix frontend run typecheck
npm.cmd --prefix frontend run test:unit
npm.cmd --prefix frontend run build
npm.cmd --prefix frontend run test:e2e
```

### 本机离线验收结果

2027 年 1 月 2 日在 Windows、PowerShell 7.6.3、Python 3.12.2、Node.js 24.14.0 和本机 Chrome 环境完成以下验证。账号、目录、预热和流式推理使用本地 HTTPS 模拟服务。升级使用本地 ZIP 和独立安装目录。

| 范围 | 结果 |
| --- | --- |
| Python 回归 | 1,344 项全部通过，含 5 项注册表、26 项提供商集成、7 项规则分析和 8 项 Windows 升级测试。 |
| 安装和恢复 | 从仅启用内置类型开始，依次复制两个包、启用、移除和恢复。三条已存模型记录恢复可用。每一步核对 350 个主程序及前端文件的哈希和 84 个 SQLite 结构对象，均保持一致。 |
| 执行与隔离 | 五类检查、图文输入、视频抽帧、规则分析、取消、跨进程刷新和任务重试通过。同账号更新凭据后旧任务沿用原绑定，换账号后系统拒绝旧任务调用新账号。 |
| Windows 升级 | 隐藏项、空目录、内容哈希、目录标识和写入时间保持一致。损坏包、路径冲突、链接、复制中断及重试均按预期处理。升级后使用原记录和用户修改的插件完成流式测试。 |
| 前端 | 静态检查、类型检查、34 项单元测试和生产构建通过。63 项浏览器测试在默认追踪配置下全部通过，包含 5 项模型管理用例、1024 和 1440 像素宽度下的模型表单及侧栏版本校验。 |
| 交付检查 | Ruff 格式化与检查、`uv lock`、`uv lock --check` 和构建资源清单核对通过。 |

默认追踪配置下的全套浏览器测试用时 7.7 分钟。机器负载较高时，可用 `npm.cmd --prefix frontend run test:e2e -- --trace=off --reporter=list` 关闭追踪录制。本机在相同断言和超时配置下用时 6.1 分钟，63 项全部通过。

### 独立扩展交接

CodeAgent 由扩展作者独立交付至 `extensions/model_providers/codeagent/`。账号认证、授权目录和路由展开、模型能力映射、供应商请求参数与刷新条件全部在包内实现。可参考 LLM_Proxy 的 `hooks/codeagent_hook.py`、`scripts/model_fetcher.py`、`scripts/token_manager.py`。主程序只依赖 v1 契约，真实上游由扩展作者使用独立测试账号验收。
