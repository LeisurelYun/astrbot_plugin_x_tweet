# Changelog

本项目遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [Unreleased] v2.0.0 —— 面向 AstrBot 新版的全量重构（待人工审阅，未提交、未发布）

> 本段记录 v2.0.0 的完整重构与后续 1:1 原生卡片精修内容。按约定**未执行 `git add` / `commit` / `push` / `tag`**，由维护者手动提交发布。此前工作树中 2026-11 两轮安全与正确性修复已合并整理进本版本，不再单独悬挂多个 Unreleased 段。

### 架构（Breaking / 结构性重构）
- **消灭星号导入与上帝类**：删除根目录历史平铺的 `x_tweet_core.py` / `x_tweet_parser.py` / `x_tweet_media.py` / `x_tweet_net.py` / `x_tweet_search.py` / `x_tweet_errors.py`（文件内容已完整迁移进新包）。`main.py` 从 **4030 行降到约 650 行**，只保留装饰器与生命周期薄接线；新建显式导入的 `x_tweet/` 包（按数据源、媒体、翻译、缓存、渲染、投递、平台适配、业务服务分模块）。`ruff.toml` 移除 `F401`/`F405` 豁免，CI 开启 `ruff format --check` 阻断检查。
- **公开导入与版本边界**：统一从 `astrbot.api` 导入 `AstrBotConfig`、`logger`、`MessageChain`、`Star`、`StarTools` 等公开符号；`metadata.yaml` 声明 `astrbot_version: ">=4.20,<5"` 并补充 `category: utility` 与 `support_platforms`。
- **跨版本兼容层 `x_tweet/compat.py`**：版本号多源读取（`astrbot.__version__` → `core.config.default.VERSION` → `importlib.metadata`，兼容 v4.20.0 等未导出 `__version__` 的版本）；按钮 handler 按能力条件注册（AstrBot 4.20–4.28 无 `button_action` 时绝不挂载回调 handler，import 零报错）。

### 配置（61 键 → 6 分组 + 导入期无损迁移）
- `_conf_schema.json` 改为 6 个 `type: object`、`collapsed: true` 的分组（`basic` / `network` / `delivery` / `translate` / `render` / `search`），替代 `show_advanced` 开关。60 个旧键全部映射保留，废弃键仅 `show_advanced`；新增约 9 个 v2 配置项（t2i 后端、代理/快速失败、OneBot 开关等）。
- **导入期迁移钩子**：在 `main.py` 顶层（AstrBot 构造 `AstrBotConfig` 裁剪未知键之前）执行迁移，**先逐字节备份原文件（含 BOM）到 `config_backups/`**（上限 5 份），再原子写回。经真实 `AstrBotConfig` 对照实验验证：不迁移旧键会被全部清除（如 `tweet_delivery` 被洗回 `media`），导入期迁移后全部非默认值 100% 保留。

### 卡片渲染（默认本地可用）
- 弃用对 AstrBot 云端 t2i `html_render` 的依赖（4.29.4 的 `render_custom_template` 硬编码走 `network_strategy`，而默认云端端点已失效；本地策略直接 `raise NotImplementedError`）。
- 新增纯本地 Pillow 卡片引擎：初版 `x_tweet/render/pillow_cards.py`（720px 基准 × 2x 超采样），随后按用户提供的 X 原生网页截图全面重写为 `x_tweet/render/x_native_cards.py`（600px 逻辑基准 × 2x 超采样，详见下方「1:1 原生 X 界面卡片」段）。
- 新增用户自定义 t2i 客户端（`render/t2i_client.py`）：支持官方 `/generate` 与通用 HTML/JSON HTML 协议自动探测与手动指定、端点自检指令 `/xt 渲染自检`、3 次失败熔断 10 分钟、失败回退 Pillow；首跳允许管理员显式配置的本地/内网地址，重定向强制拒绝内网 IP。

### 解析链、网络与翻译
- `SourceChain` 多源编排器：单源预算分配（防止第一源卡死总超时）、源健康冷却与半开探测、429 按 `Retry-After` 有界原地退避重试、`NOT_FOUND` 快速失败、**Syndication 截断正文自动继续后续源补全**（全失败才返回最佳部分结果且不置错误）、`t.co` 短链展开（兼容 HTML meta/title/JS 跳转）。
- URL 正则推文 ID 下限由 5 位放宽至 **1 位**（支持 `x.com/jack/status/20` 等早期推文）。
- 网络与代理根治：`proxy` 同时作用于解析、媒体下载、t2i 和 yt-dlp 子进程（`--proxy` 参数 + 最小环境变量）；yt-dlp 子进程超时/卸载先 `terminate()` 再 `kill()`。媒体下载分块读满、校验 `Content-Type` 与大小上限、弱引用锁并发去重。
- 翻译模型过滤：只接受 `provider_type == chat_completion` 的模型（辅以 ID 黑名单排除 embedding/rerank/tts/stt），配置的模型失效时优先取当前会话模型或首个真实对话模型，**绝不再退回 `get_all_providers()[0]` 误用 embedding 模型**。

### 平台投递、交互与工具
- 标准 `MessageChain` + 平台能力矩阵：只有支持合并转发的平台生成 `Comp.Nodes`；移除主流程对 `AiocqhttpMessageEvent._parse_onebot_json` 私有方法的引用。
- OneBot 专属扩展（表情回应 `set_msg_emoji_like` 及引用气泡链）收口到独立模块 `x_tweet/platforms/onebot.py`，直接使用组件公开 `toDict()` 转换段落；bubble 需显式开启 `onebot_enable_bubble`，协议端报错（`retcode != 0`）立即停止并回退合并转发。
- 4.29+ 按钮交互：`Comp.ActionRow` 带 `fallback_text` 与超时；`aiocqhttp` 平台只挂 URL 跳转按钮（不显示不可用的回调按钮占位文本）；按钮回调严格过滤非本插件 action_id。
- LLM 工具保留 `parse_x_tweet`、`search_x_posts`（共享缓存、支持搜索语法、返回紧凑结构化 JSON）。
- 生命周期：`terminate()` 先置停止标志并取消后台清理任务、有界等待在途任务（15s）、终止子进程，最后才关闭共享 HTTP 客户端，杜绝 `client has been closed` 报错。

### 1:1 原生 X 界面卡片（纯 Pillow，零 Playwright）
- 按用户提供的 `G:\X素材` 五张 X 原生网页截图逐像素测绘（导航标题、头像圆心与直径、文字墨迹行高、媒体框、分割线、图标列 x 坐标与配色），重写 `x_tweet/render/x_native_cards.py`，严格**不使用 Playwright 或任何浏览器内核**，离线可用。
- 新增纯 Python SVG path 解析与 4x 超采样光栅化器 `x_tweet/render/svg_icon.py` + 官方图标路径库 `svg_icons.py`（支持偶奇填充镂空，无第三方渲染依赖）。
- 四种原生布局按截图 1:1 还原：
  - **单帖详情**：顶栏返回箭头 + 居中「发帖」、左上 40px 头像、右侧名字/handle、**右上角 Grok 图标与三个点统一替换为官方 X Logo**、通栏 17px 正文、圆角媒体网格、发布时间与加粗浏览量数字、底部官方空心图标与真实收藏/点赞/回复数。
  - **楼中楼时间线**：右栏排版与真实向上追溯父推链，首楼右上角 X Logo，每层独立日期与互动计数；左栏 `x=34` 处 2.5px 引导线**只连接相邻头像之间**（浅色 `#9aa5b1` / 深色 `#4b5563`），无横向分割线、无悬空尾巴。
  - **搜索结果**：顶栏搜索胶囊动态显示用户原始输入关键词、`热门 / 最新 / 用户 / 媒体 / 列表` 五 Tab 与贴左黑色选中条、结果右栏带日期与多图网格。
  - **个人主页（part1+part2 无缝拼接）**：Banner 背景横幅**叠在大圆头像下方**（头像带 4px 白色圆环压在 Banner 上，两侧露出 Banner）、昵称/简介/链接/加入时间/关注数、`私信 / 关注` 两个胶囊按钮铺满整行、`帖子 / 回复 / 转帖 / 媒体` Tab 栏、`已置顶` 标记按账号真实置顶情况显示（无置顶则不画）。
- **细节反馈逐项落实**：
  - 底部互动图标全部采用 X 官方原版 outline/原 SVG 路径（评论气泡、转发双箭头、空心心形、空心书签、分享箭头），绝不手绘改造型；书签旁显示接口真实 `bookmarks` 收藏数。
  - 浏览量数字（如 `2.1万`）粗体黑字强调，单位「次浏览」普通灰字。
  - 正文彩色 emoji：`clean_card_text` 不再删除 emoji，改用 `draw_mixed_text` 分段绘制，自动调用系统彩色表情字体（Windows `seguiemj.ttf` / Noto Color Emoji / Apple Color Emoji）并以 `embedded_color=True` 输出彩色。
  - 发帖人下方恢复翻译来源标签「翻译自 某某语言」：Grok / FxTwitter 免费译文配内置 `assets/grok_icon.png`（取自用户提供的 Grok 图标右下角圆标，透明镂空）；本地/云端大模型译文配自绘模型 Logo + 模型短名。
  - 个人主页推文、楼中楼每层回复、搜索结果推文均在 handle 后显示「· 日期/时间」。
- 内嵌媒体与投递去重：`render.card_inline_media` 默认开启（卡片内嵌媒体网格以还原原生界面）；卡片已内嵌媒体时 `delivery.py` 不再重复另发同一批图片/视频或多余纯文本链接，关闭该开关则恢复「卡片只放文字、媒体另发」。

### 期间修复的线上 Bug
- **包导入绝对顶层导入**：清理 `main.py` / `service.py` / `render/__init__.py` 中残留的 `__import__("x_tweet.urls")` 等绝对导入，修复 AstrBot 以 `data.plugins.astrbot_plugin_x_tweet` 包名加载时的 `ModuleNotFoundError`。
- **`_session_disabled_mem` 集合误调 `.get()`**：`on_group_message` 在群内发链接时必抛 `AttributeError`，统一改为字典缓存 + KV 持久化。
- **配置属性名错误**：`main.py` 的 `self.cfg.profile_enabled` 与 `service.py` 的 `o.cfg.profile_enabled` 均修正为 `cfg.search.profile_enabled`；对 `self.cfg.*` 全链路静态扫描无遗留。
- **搜索过滤 `globals()["to_int"]` KeyError**：`search.py` 函数参数遮蔽全局函数且 ruff 清理了隐式引用导入，导致搜索指令与 `search_x_posts` 工具必崩；改为显式模块级引用并加回归测试。
- **父推链无法向上追溯**：FxTwitter 的 `replying_to` 是 handle 字符串而非字典、真实父推文 ID 在 `replying_to_status` 字符串里；`sources/base.py` 兼容字符串与字典两种形态，楼中楼可正确展开真实回复串。
- **`user.website` 为字典**：FxTwitter 主页接口的 `website` 返回 `{"url": ..., "display_url": ...}`，已在 `sources/fxtwitter.py` 与卡片绘制中兼容，避免 `AttributeError`。
- **图标/缓存安全**：`cache.py` LRU 清理改为只删本插件命名规范文件，避免误删用户自定义 `cache_dir` 中的个人图片；`Comp` 惰性获取避免无 AstrBot 环境首次导入永久为 `None`。

### 发布前整理（文档、展示图、许可证与测试脚本清理）
- **LICENSE 更换为 MIT + No Capture License（MITNC-1.1）**：采用官方 `the-shop/mitnc` v1.1 原文，版权署名 `leisurelyun`，源码头与文档 SPDX 标识统一为 `LicenseRef-MITNC-1.1`。
- **README 新增卡片样式展示**：`docs/images/` 收录 4 张用真实数据离线渲染的卡片效果图（单帖详情、楼中楼回复串、搜索结果、个人主页），README 以相对路径嵌入，展示链接来自 `https://x.com/Starsogaster/status/2096576680865497411` 及该推真实回复链/作者主页。
- **移除测试脚本**：按用户要求删除 `tests/` 与 `scripts/`（含 `ci_import_smoke.py`）以及残留缓存目录，并同步清理 CI 测试步骤、跨版本导入 job、`pyrightconfig.json`、`ruff.toml`、`CONTRIBUTING.md`、`README.md` 中的测试引用；CI 仅保留 lint、format、byte-compile 与 schema/metadata 校验。
- 删除插件根目录残留的 `data/` 目录（此前裸跑冒烟副作用），并修复测试/冒烟污染 cwd 的根因。
### 验证（本机实测）
- 离线单元测试初期 **96 项全部通过**（AstrBot 内置 Python 3.12.12）；`ruff check` 与 `ruff format --check` 零错误（发布前按用户要求移除测试脚本与 CI 测试步骤，详见下方「发布前整理」段）。
- 真实 AstrBot 4.29.4 隔离环境全生命周期冒烟：导入期迁移 → `AstrBotConfig` → `XTweetPlugin` 实例化 → `initialize()` → `terminate()` 通过。
- 使用真实 AstrBot 源码 **v4.20.0、v4.26.5、v4.29.4、v4.30.4** 分别执行隔离导入冒烟全部 `EXIT=0 PASS`（4.20/4.26 正确识别无按钮能力，4.29/4.30 正确开启按钮回调）。

## [v1.14.1] - 2026-10-25（含历史版本记录）
- 详细历史版本变更请查阅 Git 历史；v1.10–v1.14 的变更要点已在 v2.0 架构重构中保留：三色认证徽章、X 风格卡片参数（供 Pillow 引擎复刻）、主页卡片、搜索语法与合并转发、429 退避、敏感内容标记处理、SSRF 白名单与日志脱敏。
