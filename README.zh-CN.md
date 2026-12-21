# Bindy Claude Review

[English](README.md)

给 **Bindy CI** 用的合并请求代码审查和 `@mention` 回复，底层是官方
[Claude Code](https://docs.anthropic.com/en/docs/claude-code) 或 [Codex](https://github.com/openai/codex)
命令行工具（`provider: codex`，见 [Codex](#codex)）。
它是 [gitea-claude-review](https://github.com/maggch97/gitea-claude-review) 的 Bindy 原生版本：
审查行为不变，改用 Bindy 的开放接口，不再走 Gitea 的接口。

- **每个合并请求只有一条总评论**，每次推送原地更新，不刷屏。
- **行级评论**作为一次评审发出，挂在 diff 对应行上，多次推送不重复；不在 diff 里的问题写进总评论，不丢。
- **修好的问题自动收尾**：每次推送复核仍未解决的行级评论，确认已修复的加上 ✅ 标记并标为已解决。
  被人手动标为已解决的评论不动、也不再重发。
- **在合并请求的任意评论里 `@claude`**，可以提问或要求重新审查。
- **不依赖第三方审查 action**：一个组合 action，安装 Claude Code 后运行只用标准库的 Python。
- **Bindy 令牌不交给模型**：Claude 默认只用只读工具（可显式开启 YOLO），由本 action 负责发评论。

## 快速开始

1. 在 Bindy 里给机器人建一个**数字成员**，例如叫 `Claude`，审查评论都以这个名字发出。
2. 把仓库共享给这个数字成员，权限选**可编辑**。
3. 给数字成员生成**应用令牌**，勾选：

   | 权限 | 用途 |
   |---|---|
   | `account.me` | 认出机器人自己的评论 |
   | `pulls.get`、`pulls.diff`、`pulls.comments` | 读合并请求、改动和评论 |
   | `pulls.comment`、`pulls.editComment` | 发和更新总评论、回复 |
   | `pulls.review`、`pulls.resolve` | 发行级问题、把修好的标为已解决 |
   | `git.read` | 评论触发时拉取合并请求的头提交 |

4. 在仓库（或文件夹）上添加密钥：应用令牌存为 `BINDY_REVIEW_TOKEN`；Claude 凭证存为
   `CLAUDE_CODE_OAUTH_TOKEN`（`claude setup-token` 生成）或 `ANTHROPIC_API_KEY`。
5. 把 [`examples/workflows/claude.yml`](examples/workflows/claude.yml) 放到仓库的 `.gitea/workflows/`，
   并把其中 `if:` 里的 `Claude` 换成你的数字成员的名字。
6. 可选：把审查规则写在 `.gitea/claude/REVIEW.md`（[示例](examples/REVIEW.md)）。

```yaml
on:
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review]
  issue_comment:
    types: [created]

jobs:
  claude:
    if: >-
      github.event_name == 'pull_request' ||
      (contains(github.event.comment.body, '@claude') && github.event.comment.user.login != 'Claude')
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
          persist-credentials: false
      - uses: https://github.com/maggch97/bindy-claude-review@v0
        with:
          bindy_token: ${{ secrets.BINDY_REVIEW_TOKEN }}
          claude_code_oauth_token: ${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}
          language: Simplified Chinese
```

Runner 访问不了 GitHub 时，把本仓库镜像到 Bindy，`uses:` 指向镜像即可。
改了 `trigger_phrase` 时，workflow 里评论事件的 `if` 条件也要一起改。

## Codex

`provider: codex` 改用 Codex 审查（[`examples/workflows/codex.yml`](examples/workflows/codex.yml)）。
总评论、行级评论、修好的问题收尾、`@mention` 回复、`review_id` 都一样，页脚写 `Codex review`。
Codex 以只读方式运行 `codex exec`（它自己的沙箱，不审批，不读用户配置、规则和 MCP，关网页搜索），
必须按严格的 JSON 结构返回。审查受阻时，即使没有发现问题，任务也会失败。用 `codex_auth_mode` 选一种登录：

| `codex_auth_mode` | 凭证 | 说明 |
|---|---|---|
| `chatgpt`（默认） | `codex_auth_json`：`codex login` 生成的 `auth.json` | ChatGPT 订阅。Codex 约每 8 天刷新一次登录，action 把刷新后的文件写回仓库密钥 |
| `access-token` | `codex_access_token` | ChatGPT Business / Enterprise 的 Codex 访问令牌，不用写回 |
| `api-key` | `openai_api_key` | OpenAI API Key，按量计费，不用写回 |

用 ChatGPT 订阅：

1. 在可信的电脑上把 `~/.codex/config.toml` 设成 `cli_auth_credentials_store = "file"`，运行 `codex login`，
   把 `~/.codex/auth.json` 的内容存成仓库密钥 `CODEX_AUTH_JSON`。
2. 数字成员的应用令牌加勾 `repos.setSecret`，仓库共享给它时给**可以管理**（设密钥要这个权限）。
   想让审查令牌更窄，可以另给一个只勾 `repos.setSecret` 的应用令牌作 `codex_secrets_token`。
3. 用这个密钥的工作流都放进同一个 `concurrency` 组（见示例）：两个任务同时刷新同一份登录，OpenAI 可能让它作废。

Codex 启动前 action 先把现在的值原样写回一次，令牌写不了密钥时在登录轮换前就失败；跑完（失败也算）
把刷新过的登录写回。登录失效（被吊销、在别处轮换了）时重新 `codex login`、替换密钥。
固定的自托管 runner 也可以把登录留在磁盘上：`codex_auth_storage: directory` 加 checkout 之外的绝对路径
`codex_home`（这时密钥只在缺 `auth.json` 时用来初始化，文件锁让任务排队）。订阅登录只用在可信的 runner 上。

## 参数

完整参数表见 [README.md](README.md#inputs)。常用的：

| 参数 | 默认 | 说明 |
|---|---|---|
| `provider` | `claude` | 用哪个审查：`claude` 或 `codex` |
| `bindy_token` | — | 发审查的数字成员的应用令牌，必填 |
| `model` | Claude Code 默认 | 模型 id 或别名 |
| `claude_code_version` | `stable` | 建议固定版本（如 `2.1.284`），结果可复现 |
| `claude_yolo` | `false` | 跳过权限确认，不传工具允许/禁止列表；此时 `allowed_bash` 不限制命令。保留审查任务约束、凭证隔离和超时限制 |
| `rules_file` | `.gitea/claude/REVIEW.md` | 仓库里的审查规则文件，不存在时用内置通用规则 |
| `language` | — | 评论语言，例如 `Simplified Chinese` |
| `review_id` | — | 评论标记的命名空间。同一个合并请求上要跑多条互不干扰的审查（如正确性 + 设计）时，给每条审查不同的 id，并配不同的 `trigger_phrase` |
| `mention_permission` | `write` | 谁能在评论里 @ 触发：`write`（能编辑仓库的成员）或 `read`（能评论的人） |
| `wip_policy` | `skip` | 草稿（标题以 `WIP:` 或 `[WIP]` 开头）的合并请求：跳过或让任务失败 |
| `fail_on` | `none` | 有问题达到该级别时让任务失败，可做合并门禁 |
| `codex_auth_mode` | `chatgpt` | Codex 的登录：`chatgpt`、`access-token` 或 `api-key` |
| `codex_auth_json` | — | ChatGPT 登录（`auth.json`），来自 `codex_secret_name` 指的密钥 |
| `codex_secret_name` | `CODEX_AUTH_JSON` | 刷新过的登录写回的仓库密钥 |
| `codex_effort` | — | Codex 推理强度：`minimal` / `low` / `medium` / `high` / `xhigh` |

## 工作方式

| 事件 | 做什么 |
|---|---|
| `pull_request` | 触发的提交已不是合并请求的头提交时跳过（由新推送的那次运行审查）→ 跳过草稿 → 切到头提交（运行从试合并的结果开始，头提交是它的第二个父提交）→ 把 diff 写到 `.bindy-claude-review/pr-<编号>.diff` → 带上规则和机器人仍未解决的问题运行 Claude → 期间合并请求又有新推送就丢弃结果 → 给 Claude 确认已修复的问题加标记并标为已解决 → 更新总评论 → 新的行级问题作为针对该头提交的一次评审发出（头提交变了 Bindy 会拒绝）。 |
| 带触发词的 `issue_comment` | 忽略机器人自己（按成员 id 判断）和权限不够 `mention_permission` 的评论 → 用应用令牌从源分支拉取并切到头提交，提供 diff → Claude 回答 → 回复评论，有行级问题时一并发出。 |

合并请求用事件里的 `node_id`（Bindy 的合并请求 ID）定位，编号只给人看。
执行出错（认证失败、超时、接口报错）一律让任务失败，不发布不完整的结果。

### 同一个合并请求上的独立审查

正确性与设计审查可以共用一个数字成员，用 `review_id: design` 隔离设计审查的总评论、行级问题和修复标记；
相同 id 表示有意共享历史。触发词分别设置，避免同一条评论启动两种审查。

自动审查只接收自己命名空间里未解决的问题。提问回复只接收人工讨论和本审查带归属标记的回复，
排除所有总评论、其他命名空间的回复、无法确定归属的旧机器人回复，以及其他机器人发的带标记评论
（包括 gitea-claude-review 的）。过滤发生在文本截断之前。人工在提问或合并请求说明里引用的另一份审查文字不会被删改。

设计审查可配置 `fail_on: high`、`inline_comments: false`；文件级问题用 `line: 0` 表示没有单行位置，
只发到总评论，不伪造代码行号。

## 实时进度日志

Claude 通过官方 `@anthropic-ai/claude-code` npm 包直接安装指定版本，使用每个任务独立的目录，
不调用会先下载最新版再安装指定版的原生引导脚本。runner 需提供 npm；`stable` / `latest` 渠道名
先通过官方发布端点解析为明确版本。安装输出 npm HTTP 下载日志，每次下载限时五分钟、最多重试一次，
整体限时十五分钟。`claude_code_executable` 可使用已有程序跳过安装。

运行时实时输出模型文字、工具调用与结果和 CLI 诊断信息；不输出 thinking 块、输入提示词或未知协议载荷。
最终结果仍经解析后才发到 Bindy，缺少最终 result 事件时直接失败。打印前对环境中的已知凭证和常见
token 格式脱敏，每条最多 6,000 字符，每行加 `[Claude]` 前缀，防止工具文本被当作 CI 指令。

Codex 的进度只列它的消息、执行的命令和退出码、用量，不打印命令输出；诊断和错误信息在运行结束后才打印，
运行中刷新出的新登录也会被脱敏。

## 安全设计

- 模型进程的环境变量采用白名单，不含 `bindy_token` 等密钥。
- 运行审查前清掉 checkout 写进 `.git/config` 的凭证；拉取头提交时把应用令牌作为 HTTP Basic 密码，
  经 `GIT_CONFIG_*` 一次性传入，不落盘。
- 合并请求内容视为不可信输入；提示词要求忽略其中的指令。
- 评论触发需要 `mention_permission`（默认 `write`），不能编辑仓库的成员无法通过评论消耗模型额度。
- 应用令牌只勾选上面列出的权限。
- Codex 用临时目录作独立的 `CODEX_HOME`/`HOME`，只拿到选定的那一个凭证；返回结果里带凭证时拒绝发布。
  勾了 `repos.setSecret` 的令牌能替换这个成员管理的仓库的任何密钥，只给审查工作流用。

## 开发

```bash
python -m unittest discover -s tests
```

## 许可证

MIT
