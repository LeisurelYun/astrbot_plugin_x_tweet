<!-- SPDX-License-Identifier: MIT · 作者：leisurelyun -->

## 改了什么

<!-- 一句话说明，附相关 issue（如有） -->

## 为什么

<!-- 问题背景 / 复现路径 / 取舍说明 -->

## 影响范围

- [ ] 改动了解析 / 网络链路
- [ ] 改动了媒体下载或缓存
- [ ] 改动了配置项（`_conf_schema.json` 与代码读取是否同步？是否新增/删除键？）
- [ ] 改动了用户可见行为（README / `metadata.yaml` 的 help 是否同步？）
- [ ] 涉及凭据、URL 或外部输入（是否已脱敏日志、校验目标？）

> **删除或改名任何配置键都会导致用户已保存的值在重载时被清除**，请优先保留旧键并做兼容。

## 验证

- [ ] `ruff check .`
- [ ] `python -m unittest discover -s tests`
- [ ] `python -m compileall -q .`
- [ ] 在真实 AstrBot + 目标平台适配器上加载/重载插件，并验证相关命令或富媒体送达

**不要在 PR 里贴 Cookie、代理地址、token 或含 query 的完整 URL。**
**不要运行会连接外网的冒烟测试**；安全相关改动请在描述里写明人工复核结论。
