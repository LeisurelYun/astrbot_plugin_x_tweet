<!-- SPDX-License-Identifier: LicenseRef-MITNC-1.1 · 作者：leisurelyun -->

# 贡献指南

## 环境

- Python 3.12（与 AstrBot 内置运行时一致），AstrBot >= 4.20, <5。
- 本地验证：把本目录放到 AstrBot 的 `data/plugins/` 下，重启或在管理界面重载插件。
- 代码检查工具：`pip install ruff pyyaml`。

## 代码规范

- 单行不超过 120 字符；提交前跑 `ruff check .`与 `ruff format --check .`。
- 不引入 `requests`，网络一律走 `httpx.AsyncClient`，设置超时并处理取消与非 2xx。
- 长时间文件 / 网络 / 计算操作不能阻塞事件循环；后台任务要可追踪、可取消，`terminate()` 要清理。
- **所有外部 URL、重定向目标、文件名都视为不可信数据**：进入网络、下载或子进程前必须经 `x_tweet/net.py` 校验。
- 代理 / Cookie / URL query / 完整聊天内容 / 完整模型回复不得写入日志；对用户回显的状态信息要脱敏。
- 会话级状态按 `unified_msg_origin` 分桶或使用 `ContextVar`，不要用实例级全局变量。
- 配置项与 `_conf_schema.json` 保持一一对应，代码侧对数值做范围夹取。**不要删除既有配置键**：AstrBot 加载时会清除 schema 之外的用户配置值。
- 高风险 / 不可逆操作（清理、发送、外部发布）要有权限、预览、确认与幂等路径。

## 提交与 PR

- 提交信息使用 Conventional Commits：`feat:` / `fix:` / `docs:` / `refactor:` / `test:` / `ci:` / `chore:`，可带 scope，例如 `fix(media): 拒绝非媒体响应`。
- PR 描述按模板填写影响范围与验证结果；不要贴任何凭据。
- **不要运行会连接外网的冒烟测试**；安全相关改动请写清人工复核结论，由维护者在真实环境验证。
- 欢迎先开 issue 讨论再动手，尤其是涉及新数据源、新配置项或行为默认值变更的改动。

## 版本与 CHANGELOG

- 遵循 SemVer 与 Keep a Changelog；每个发布版本对应一个 annotated tag 和一条 Release 记录。
- 版本号以 `metadata.yaml` 为唯一来源，不要在源码文件头硬编码版本。
- 未发布的改动写入 `CHANGELOG.md` 的 `[Unreleased]` 段，确认发布时再归到具体版本。

## 本地验证

```bash
python -m compileall -q main.py x_tweet
ruff check .
ruff format --check .
```

涉及插件加载、WebUI、命令注册、富媒体送达的验证请在真实 AstrBot 与目标平台适配器中完成（在插件目录改动后于 WebUI 重载插件），静态语法检查不能替代。

<!-- 作者：leisurelyun -->
