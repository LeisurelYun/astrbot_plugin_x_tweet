# astrbot_plugin_x_tweet —— X/Twitter 推文解析与原生卡片

自动解析群聊与私聊里的 X / Twitter 推文链接、个人主页与短链，支持**本地纯 Pillow 原生 X 界面卡片**（还原 X 网页版排版，无需 Playwright 或外部渲染服务）、图片与视频、自动翻译、楼中楼、黑白名单与带语法的搜索，并为 AI 提供 `parse_x_tweet` 与 `search_x_posts` 两个工具。

**注意！由于平台的特殊性质，建议你配置好黑名单（关键词和作者），由你使用本插件造成的一切后果由你本人负责。**

**默认屏蔽色情、赌博、广告拉群类内容，可按需增删**

前置条件：

`1.网络：FxTwitter 在国内需要代理。系统已设 HTTPS_PROXY 时插件自动沿用，也可在配置里填 proxy。`

`2.yt-dlp：仅当接口没给 MP4 直链时才用。会自动探测 PATH，也可在配置里指定路径。`

`3.Pillow依赖。`

## 卡片样式展示

以下效果图均由本插件内置的原生 Pillow 卡片引擎离线绘制生成。

### 1. 单帖详情卡片（原生 post 详情页）

预览数据来自真实推文：`https://x.com/Starsogaster/status/2096576680865497411`。
还原点：返回栏 + 居中标题、圆形头像与认证徽章、右上角官方 X Logo（替代原网页右上角的 Grok 与三点）、正文彩色 emoji 混排、内嵌圆角媒体网格、发布时间与粗体浏览量数字、底部官方空心图标与真实收藏/点赞/回复数。

![单帖详情卡片](docs/images/card_post.png)

### 2. 楼中楼时间线卡片（回复串串联）

预览数据来自上述推文的**真实回复链**：`@Isolation8964` 原帖 → `@Starsogaster` 回复。
还原点：右栏正文排版、左侧连续竖向时间线引导线（只连接相邻头像之间，无多余横向分割线与悬空尾巴）、每层回复独立显示日期与互动计数。

![楼中楼时间线卡片](docs/images/card_thread.png)

### 3. 搜索结果卡片

预览数据来自关键词 `照片` 检索到的真实推文。
还原点：顶部搜索胶囊框（动态显示当前搜索关键词）、`热门 / 最新 / 用户 / 媒体 / 列表` Tab 栏与贴左黑色选中条、`y=108` 分割线、右栏结果卡片（含日期、多图网格、互动计数与引用）。

![搜索结果卡片](docs/images/card_search.png)

### 4. 个人主页卡片

预览数据来自上述推文作者 `@Starsogaster` 的真实个人主页（含真实 Banner 背景横幅、头像与近期推文）。
还原点：主页 Banner 背景横幅叠在大圆头像下方（头像带白色圆环压在背景图上）、昵称与 handle、简介与链接/加入时间/关注数、`私信 / 关注` 两个按钮铺满整行、`帖子 / 回复 / 转帖 / 媒体` Tab 栏、`已置顶` 标记按账号真实置顶情况自动显示（无置顶则不画），下方接完整推文列表。

![个人主页卡片](docs/images/card_profile.png)

## 兼容版本（v2.0 起）

| 项目 | 支持情况 |
| --- | --- |
| AstrBot 版本 | **>=4.20, <5**（兼容 4.20.0 / 4.26.5 / 4.29.4 / 4.30.x） |
| Python 版本 | >= 3.10（推荐 3.12，与 AstrBot 4.20+ 官方运行环境一致） |
| 卡片渲染 | 默认**纯本地 Pillow 自绘原生 X 界面**（离线可用、自带 SVG 矢量图标光栅化与彩色 emoji 字体混排）；可选用户自建的 **t2i 渲染服务**（双协议自检 + 熔断） |
| 消息按钮 | **AstrBot >= 4.29** 且平台支持原生按钮时自动开启（QQ 官方机器人、Telegram、Discord、飞书、Kook、WebChat 等）。`aiocqhttp`（NapCat / Lagrange / LLOneBot）因 OneBot v11 协议本身不支持回调按钮，只显示卡片，不显示「Button unavailable」占位串。低版本 AstrBot（4.20–4.28）自动不挂载按钮 handler。 |

## 核心功能

- **自动解析**：发送 `x.com` / `twitter.com` / `t.co` / `fxtwitter` 等推文链接或主页链接即可触发；支持短数字 ID；同群同推冷却防刷屏。
- **原生界面 1:1 卡片（纯 Pillow，无 Playwright）**：
  - **单帖详情**：右上角 Grok 与三点统一替换为官方 X Logo；官方原版 outline SVG 图标；书签旁显示接口返回的真实收藏数 `bookmarks`；浏览量数字加粗黑体强调；正文彩色 emoji 由系统彩色表情字体（如 `seguiemj.ttf`）绘制。
  - **楼中楼时间线**：真实向上追溯 `replying_to_status` 父推链；左栏 2.5px 宽灰色引导线只连相邻头像之间，无横向贯穿线与悬空尾巴。
  - **搜索结果**：搜索框动态显示用户输入的原始搜索词，Tab 选中条按原网页为贴左黑色条。
  - **个人主页**：Banner 叠在大圆头像下方，`私信 / 关注` 铺满整行，置顶标记按真实置顶判断，支持展示多条近期推文。
  - **翻译来源标签**：在发帖人下方显示「翻译自 某某语言」。Grok / FxTwitter 免费翻译配官方 Grok 图标（内置于 `assets/grok_icon.png`）；本地/云端大模型翻译配自绘模型 Logo 与模型名。
  - 默认卡片内嵌媒体网格（`render.card_inline_media = true`），卡片已内嵌媒体时不会重复另发同一批图片或多余纯文本链接；关闭该开关则改回「卡片只放文字、图片另发」。
- **翻译**：优先 FxTwitter 免费译文（缺失自动重试），仍无译文才回退大模型（严格过滤只选对话模型，绝不把正文发给 embedding/rerank 模型）；`text_content_mode` 支持原文+译文 / 只发原文 / 只发译文。
- **楼中楼与引用**：支持 `forward`（合并转发）、`card`（长图卡片）、`text`（纯文本分层），以及可选的 `bubble`（逐层引用气泡）。
  - `bubble` 隔离在 `x_tweet/platforms/onebot.py`：仅在平台为 `aiocqhttp`、`thread_delivery=bubble` 且显式开启 `onebot_enable_bubble` 时调用协议端接口；任一层失败立即停止裸协议调用，剩余楼层自动回退合并转发。
- **按钮交互（4.29+）**：支持回调按钮的平台可在卡片下方看到「查看原推」「原文 / 译文」「展开引用」按钮。回调按 `Button.id` 路由，不误触其他插件按钮。
- **搜索**：`/xt 搜索 关键词 from:账号 -排除词 min_faves:500`；未配置账号列表时按关键词用 FxTwitter typeahead 自动匹配相关账号，并自动过滤转帖。

## 配置说明（6 个折叠分组）

v2 将原来的平铺配置键整理为 6 个可折叠分组（`type: object`, `collapsed: true`）：

1. **basic（基础与内容过滤）**：开关、禁用会话、冷却、贴表情、错误提示、缓存目录与容量/清理周期、敏感内容过滤与黑白名单。
2. **network（网络、代理与解析源）**：代理地址、请求超时、单次解析总时限、解析源顺序、镜像开关与实例列表、确认不存在时快速失败。
3. **delivery（媒体与投递方式）**：推文交付（混排 / 卡片 / 纯文本）、图片视频开关与上限、yt-dlp / cookie、楼中楼模式与合并转发阈值、OneBot 引用气泡开关。
4. **translate（翻译与正文展示）**：翻译模式（关 / 自动 / 仅免费 / 仅大模型）、正文展示、目标语言、对话模型选择器与超时、免费译文重试次数、短文本阈值。
5. **render（卡片样式与渲染服务）**：浅/深/自动主题与深色时段、渲染后端（`pillow` / `t2i` / `auto`）、自定义 t2i 地址与协议、自检超时、失败回退 Pillow、卡片内嵌媒体开关、自定义字体路径。
6. **search（搜索与个人主页）**：搜索开关、账号列表与上限、返回条数与交付方式、补译文、时间窗口、个人主页开关与交付方式。

### 从旧版（v1.14 及更早）升级：配置无损迁移

- AstrBot 加载插件的顺序是「**先 import 模块 → 再按 `_conf_schema.json` 创建 `AstrBotConfig` 并删除未知键**」。如果迁移写在 `__init__` 里，旧键会在插件启动前就被 AstrBot 删掉。
- 本插件在 `main.py` 顶层（类定义之前）执行 `migrate_legacy_config_file()`：
  1. 先检查配置文件是否存在旧平铺键；若是新安装或已迁移则立即返回（幂等）。
  2. 将原始配置字节（含 BOM）**逐字节备份**到 `data/plugin_data/astrbot_plugin_x_tweet/config_backups/config_pre_v2_*.json`（最多保留最新 5 份）。
  3. 按映射表把旧键写入新分组（已存在的分组值优先），移除废弃的 `show_advanced`，通过 `.v2tmp` + `os.replace` 原子写回。

## 卡片渲染与自定义 t2i 服务

- 默认 `render.render_backend = "pillow"`：纯本地 Pillow 绘制，字体按「自定义路径 → 微软雅黑 / PingFang → Noto CJK / 文泉驿扫描」自动解析，彩色 emoji 自动寻找系统彩色表情字体（Windows `seguiemj.ttf` / Linux `NotoColorEmoji.ttf` / macOS `Apple Color Emoji.ttc`）。
- 若你有自建渲染服务（例如 `http://127.0.0.1:8999` 或内网 NAS）：
  1. 在 `render.t2i_custom_endpoint` 填入地址（本地/内网地址允许作为首跳目标，但任何 302 重定向跳内网仍会被 SSRF 防护拒绝）。
  2. `render_backend` 选 `auto` 或 `t2i`。协议可选 `auto`（依次探测 AstrBot 官方 `/generate` 协议、直接 POST HTML 的通用渲染端点、JSON `{html}` 协议）或手动指定。
  3. 发送 `/xt 渲染自检`（管理员）查看端点连通性、识别出的协议、延迟与返回图片尺寸。
  4. t2i 连续失败 3 次进入 10 分钟熔断；开启 `render_fallback_to_pillow`（默认开）时任何 t2i 失败都会自动用本地 Pillow 出图。

## 网络、代理与解析降级链

- 配置 `network.proxy` 后：HTTP 客户端（解析、t.co、图片、头像、t2i）和 yt-dlp 子进程（`--proxy` 与环境变量）都会使用该代理；代理日志与 `/xt 状态` 会脱敏（隐藏账号密码）。
- 降级链默认 `fxtwitter → mirror → syndication → oembed`，支持 `network.parse_source_order` 自定义顺序：
  - 单源分配剩余预算的一部分（避免第一个源卡满总超时，饿死后面的兜底源）；
  - 连续失败（网络 / 5xx）达阈值进入冷却，429 按 `Retry-After` 退避；
  - **Syndication 长文截断补全**：Syndication 返回的正文若被截断，会继续尝试后续源拿全文；
  - SSRF 防护：媒体下载、t.co 展开逐跳手动跟随重定向并校验域名白名单与私网 IP，限制最大响应字节数；下载文件校验 `Content-Type`，只写 `.part` 原子改名，读满全部流数据块防截断。

## 指令一览

| 指令 | 说明 |
| --- | --- |
| `/xt 状态` | 查看运行状态、缓存统计与各解析源健康/冷却状态（敏感信息脱敏） |
| `/xt 翻译 <语言>` | 临时切换当前会话翻译目标语言（如 `ja`、`zh-cn`；发 `/xt 翻译 默认` 恢复），通过 KV 存储跨重载保留 |
| `/xt 主页 <账号>` | 解析指定账号的个人资料卡与最近推文 |
| `/xt 搜索 <关键词>` | 检索推文，支持 `from:账号`、`@账号`、`-排除词`、`min_faves:N` |
| `/xt 关闭` / `/xt 开启` | 按会话关闭/恢复自动解析（仅管理员，持久化到 KV） |
| `/xt 清理 [确认]` | 预览待清理文件数量，加 `确认` 才真正删除（仅管理员） |
| `/xt 渲染自检` | 检测自定义 t2i 端点协议与连通性（仅管理员） |

## LLM 工具

- `parse_x_tweet`：输入推文链接、主页链接、@账号或数字 ID（留空取当前会话最近解析的推文），返回紧凑 JSON（含正文、译文、作者、互动指标、媒体直链、引用摘要）。
- `search_x_posts`：输入核心关键词（支持 `from:`、`-词`、`min_faves:`）与可选账号列表，返回结构化 JSON 结果。工具与自动解析共享磁盘与内存缓存。

## 代码结构

```
main.py                  # 薄入口：装饰器注册、导入期配置迁移钩子、生命周期管理
assets/grok_icon.png     # 内置官方 Grok 图标（用于翻译来源标签，透明背景）
docs/images/             # README 展示的四种卡片效果图
x_tweet/
  compat.py              # AstrBot 跨版本能力探测与公开 API 入口（>=4.20,<5）
  config.py              # 6 分组 schema 定义与导入期迁移器（自动备份 + 原子写）
  models.py / errors.py  # 纯数据模型与结构化 ErrorKind
  urls.py / net.py       # URL/ID 正则、SSRF 白名单与统一 HTTP 客户端工厂
  sources/               # FxTwitter / Mirror / Syndication / oEmbed 四源 + SourceChain 熔断/预算编排
  media.py / cache.py    # 流式媒体下载与多级 LRU 缓存（防误删用户文件）
  translate.py           # 免费翻译优先 + 严格对话模型过滤的 LLM 兜底
  render/                # 本地原生 X 卡片绘制器 + SVG 图标光栅化 + 自定义 t2i 客户端
  delivery.py            # 跨平台消息链投递规划（卡片内嵌媒体自动去重）
  platforms/             # 平台能力矩阵 caps.py 与隔离的 OneBot 扩展 onebot.py
  service.py             # 搜索、主页聚合、工具序列化等业务编排
```

## 卸载与数据清理

- 插件缓存默认存放在 AstrBot 的 `data/plugin_data/astrbot_plugin_x_tweet/cache/`（若自定义了 `cache_dir` 以配置为准），配置备份位于同级的 `config_backups/`。
- 定时清理与 `/xt 清理` 只会删除带有本插件命名特征的媒体/JSON 缓存文件，不会误删用户自定义目录里的个人图片。
- 卸载插件后如需彻底清理，可手动删除 `data/plugin_data/astrbot_plugin_x_tweet/` 与 `data/config/astrbot_plugin_x_tweet_config.json`。

## 许可证（License）

本项目采用 **MIT + No Capture License（MITNC-1.1）**，完整条款见 [LICENSE](LICENSE)。

## 其他

数据源为第三方非公开官方 API（FxTwitter、Syndication CDN、oEmbed），存在限速、403 或失效风险，无 SLA。使用时请遵守当地法律与平台条款；不要在高并发环境滥用公共免费端点。

`本项目使用了Vibe Coding · 参与的模型有：Qwen 3.8 MAX | DeepSeek V4.1 Flash | Kimi K3.2 Flash`

感谢这些模型的参与和付出。

感谢您看到这里。