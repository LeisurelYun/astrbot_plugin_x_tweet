# -*- coding: utf-8 -*-
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
"""配置模型、分组 schema 单一事实源与导入期无损迁移器。

为什么迁移必须在 import 阶段执行：
    AstrBot 加载插件的顺序是「先 import main.py → 再构造 AstrBotConfig(schema=...)」
    后者会调用 check_config_integrity 把 schema 之外的旧平铺键当场删掉并写盘。
    因此 main.py 顶层（class XTweetPlugin 之前）调用 migrate_legacy_config_file()，
    先备份旧文件字节，再把旧键映射进 6 个 object 分组并原子写回，即可无损迁移。
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .compat import astrbot_data_dir, astrbot_config_dir
from .urls import PLUGIN_NAME, normalize_translate_lang

DEPRECATED_LEGACY_KEYS: tuple[str, ...] = ("show_advanced",)

SCHEMA_SPEC: dict[str, Any] = {
    "basic": {
        "type": "object",
        "description": "基础与内容过滤",
        "collapsed": True,
        "items": {
            "enabled": {
                "description": "启用自动解析",
                "type": "bool",
                "hint": "关闭后群内发送推文链接将不再自动解析，LLM 工具 parse_x_tweet 仍然可用；单个会话可用 /xt 关闭 单独禁用",
                "default": True,
            },
            "disabled_sessions": {
                "description": "禁用自动解析的会话",
                "type": "list",
                "hint": "填 unified_msg_origin（格式 "
                "平台实例ID:消息类型:会话ID），一行一个；管理员也可在对应会话发 /xt 关闭 临时关闭，重启后以本配置为准",
                "default": [],
            },
            "cooldown_seconds": {
                "description": "同群同链接冷却时间（秒）",
                "type": "int",
                "hint": "防止短时间内重复解析同一条链接刷屏，0 = 不限制",
                "slider": {"min": 0, "max": 120, "step": 5},
                "default": 30,
            },
            "emoji_reply": {
                "description": "解析成功后贴表情",
                "type": "bool",
                "hint": "成功解析后给你的那条消息加一个表情回应（QQ 通过 OneBot 扩展接口实现；后端不支持时自动跳过）。静默优先，默认关闭",
                "default": False,
            },
            "emoji_id": {
                "description": "表情 ID",
                "type": "text",
                "hint": "默认 128077（👍，6 位 QQ 表情 ID，适用于 Lagrange）。NapCat / go-cqhttp 用 3 位 "
                "ID 可填 144；失败时会自动换另一种编码重试",
                "default": "128077",
            },
            "send_error_hint": {
                "description": "解析失败时在群内提示",
                "type": "bool",
                "hint": "解析失败时只记录日志；为避免刷群，非预期异常的提示仅管理员可见。业务性提示（如推文不存在、命中黑名单）不受影响",
                "default": True,
            },
            "cache_dir": {
                "description": "缓存目录",
                "type": "text",
                "hint": "留空即用 AstrBot 规范位置 "
                "data/plugin_data/astrbot_plugin_x_tweet/cache（默认合规）。开放自定义是考虑到部分用户磁盘空间不足、需要把缓存挪到数据盘，属用户显式配置；目录不可用时会自动回落到默认位置",
                "default": "",
            },
            "cache_max_files": {
                "description": "媒体缓存文件数上限",
                "type": "int",
                "hint": "超出上限时按最久未使用顺序清理，0 = 不清理",
                "slider": {"min": 0, "max": 2000, "step": 50},
                "default": 300,
            },
            "cache_cleanup_interval": {
                "description": "定时清理缓存间隔（小时）",
                "type": "int",
                "hint": "按该间隔在后台清理媒体缓存与超过 7 天的解析结果。0 = 不开启定时清理（启动时仍清理一次）",
                "slider": {"min": 0, "max": 168, "step": 1},
                "default": 0,
            },
            "block_sensitive": {
                "description": "跳过上游标记为敏感的内容",
                "type": "bool",
                "hint": "上游标记 possibly_sensitive 的推文只发占位提示，不下载正文与媒体；关闭则照常发送",
                "default": True,
            },
            "blocked_keywords": {
                "description": "黑名单关键词",
                "type": "list",
                "hint": "解析与搜索共用这一份：命中即跳过解析、也不出现在搜索结果里（大小写无关）。默认屏蔽色情、赌博、广告拉群类内容，可按需增删",
                "default": [
                    "nsfw",
                    "porn",
                    "porno",
                    "xxx",
                    "r18",
                    "onlyfans",
                    "18+",
                    "约炮",
                    "色情",
                    "裸聊",
                    "福利姬",
                    "博彩",
                    "赌博",
                    "赌场",
                    "六合彩",
                    "加微信",
                    "加群",
                    "扫码进群",
                    "私聊我",
                    "优惠券",
                    "返利",
                    "刷单",
                    "兼职日结",
                    "代理招商",
                ],
            },
            "blocked_authors": {
                "description": "黑名单作者",
                "type": "list",
                "hint": "这些账号的推文不再自动解析，填 @用户名 或直接填用户名均可，一行一个",
                "default": [],
            },
        },
    },
    "network": {
        "type": "object",
        "description": "网络、代理与解析源",
        "collapsed": True,
        "items": {
            "proxy": {
                "description": "代理地址",
                "type": "text",
                "hint": "例如 http://127.0.0.1:7890。留空则由 httpx 自动读取环境变量 HTTPS_PROXY / "
                "HTTP_PROXY / ALL_PROXY。含账号密码时日志与状态只显示脱敏后的地址；注意 secret "
                "仅遮罩面板，配置文件里仍是明文",
                "secret": True,
                "default": "",
            },
            "request_timeout": {
                "description": "网络请求超时（秒）",
                "type": "int",
                "hint": "解析接口与媒体下载的超时时间",
                "slider": {"min": 5, "max": 120, "step": 5},
                "default": 20,
            },
            "total_timeout": {
                "description": "单次解析总时限（秒）",
                "type": "int",
                "hint": "整条解析链路的预算；超时后在途请求在循环边界中止并降级为原链接，避免单条复杂链接长时间占住连接",
                "slider": {"min": 15, "max": 300, "step": 5},
                "default": 90,
            },
            "parse_source_order": {
                "description": "解析源优先级顺序",
                "type": "text",
                "hint": "按顺序尝试，先成功者即采用。可填 fxtwitter / mirror / syndication / "
                "oembed（逗号分隔）。想要完整的点赞转发浏览数据就用 fxtwitter "
                "打头；未列出的源会自动补到末尾，留空即用默认",
                "default": "fxtwitter, mirror, syndication, oembed",
            },
            "enable_mirror_sources": {
                "description": "启用镜像实例轮询",
                "type": "bool",
                "hint": "FxTwitter "
                "主站整体故障时的第二级保障：按下方列表顺序轮询镜像实例，任一成功即返回。列表为空时不会发出任何镜像请求",
                "default": True,
            },
            "mirror_fx_instances": {
                "description": "镜像实例列表",
                "type": "list",
                "hint": "镜像 API 地址，一行一个（如 https://api.vxtwitter.com）。同时兼容 "
                "FxTwitter 同构与 vx 系两种格式；公共镜像不稳定（会 403 或 TLS "
                "断开），请填自己验证可用的",
                "default": [],
            },
            "not_found_fast_fail": {
                "description": "确认推文不存在时快速返回",
                "type": "bool",
                "default": True,
                "hint": "开启后，上游明确返回 404/410（推文不存在或已删除）时不再逐个慢速尝试剩余源，节省等待时间",
            },
        },
    },
    "delivery": {
        "type": "object",
        "description": "媒体与投递方式",
        "collapsed": True,
        "items": {
            "tweet_delivery": {
                "description": "推文的发送方式",
                "type": "string",
                "options": ["media", "card", "text"],
                "labels": ["文字 + 媒体混排", "X 风格卡片（媒体另发）", "纯文本（不下载媒体）"],
                "hint": "media：正文与图片视频混排成一条消息。card：渲染成 X "
                "风格卡片图片，卡片不内嵌媒体——图片按顺序进一条合并转发，视频单独发；引用主贴不再单独发（已渲染在卡片里）",
                "default": "media",
            },
            "send_images": {"description": "发送推文图片", "type": "bool", "default": True},
            "send_videos": {
                "description": "发送推文视频",
                "type": "bool",
                "hint": "视频需要下载到本地后上传，速度较慢；关闭后只发送视频链接",
                "default": True,
            },
            "image_size": {
                "description": "图片尺寸",
                "type": "string",
                "options": ["orig", "large", "medium", "small"],
                "labels": ["原图（最大）", "大图 2048px", "中图 1200px（推荐）", "小图 680px"],
                "hint": "通过 pbs.twimg.com 的 ?name= 参数按需取图，档位越小下载越快越省流量",
                "default": "medium",
            },
            "max_images": {
                "description": "单条推文最多发几张图",
                "type": "int",
                "hint": "超出部分只发送链接",
                "slider": {"min": 1, "max": 4, "step": 1},
                "default": 4,
            },
            "max_image_size": {
                "description": "单张图片大小上限（MB）",
                "type": "int",
                "hint": "超过上限时降级为发送图片原链接",
                "slider": {"min": 1, "max": 50, "step": 1},
                "default": 10,
            },
            "max_video_size": {
                "description": "视频大小上限（MB）",
                "type": "int",
                "hint": "超过上限时不下载，直接发送视频原链接",
                "slider": {"min": 5, "max": 500, "step": 5},
                "default": 50,
            },
            "download_timeout": {
                "description": "视频下载超时（秒）",
                "type": "int",
                "slider": {"min": 30, "max": 600, "step": 30},
                "default": 180,
            },
            "yt_dlp_path": {
                "description": "yt-dlp 路径",
                "type": "text",
                "hint": "视频无直链时用它下载。留空自动从 PATH 查找；也可填 python 走 python -m yt_dlp",
                "default": "",
            },
            "cookie_file": {
                "description": "yt-dlp cookies 文件",
                "type": "text",
                "hint": "选填。视频下载频繁失败时可导出浏览器 cookies.txt 并填绝对路径。请勿把文件放进插件目录（会被 git "
                "跟踪）；插件不会在日志中输出该路径，且只会对校验过的目标使用 cookies。secret 仅遮罩面板，不等于加密存储",
                "secret": True,
                "default": "",
            },
            "thread_split": {
                "description": "引用 / 回复的主贴单独发一条",
                "type": "bool",
                "hint": "开启后主贴会二次解析并单独发一条（带译文与媒体）。默认关闭以减少群内消息条数；card "
                "交付模式下主贴不再单独发（引用信息在卡片里）",
                "default": False,
            },
            "thread_chain_depth": {
                "description": "楼中楼最多解析几层",
                "type": "int",
                "hint": "一条推文引用 / 回复另一条时顺着往上找，最多几层（含你发的链接本身）。1 = 只解析这一条。默认 2 "
                "层，减少请求数与群内消息数",
                "slider": {"min": 1, "max": 10, "step": 1},
                "default": 2,
            },
            "thread_delivery": {
                "description": "楼中楼的发送方式",
                "type": "string",
                "options": ["forward", "card", "text", "bubble"],
                "labels": ["合并转发（每层一个节点）", "X 风格卡片（长图）", "纯文本分层", "逐层引用气泡（仅 OneBot）"],
                "hint": "forward：一条合并转发；card：整条楼渲染成 X "
                "风格长图（图片视频另发）；text：纯文本分层展示；bubble：逐层引用气泡（仅 "
                "aiocqhttp，且需开启下方 onebot_enable_bubble，失败自动回退合并转发）",
                "default": "forward",
            },
            "thread_merge_min_nodes": {
                "description": "楼层数达到几条就用合并转发",
                "type": "int",
                "hint": "只对 forward 交付生效。填 2 表示只要有主贴就用合并转发",
                "slider": {"min": 2, "max": 10, "step": 1},
                "default": 3,
            },
            "thread_merge_media": {
                "description": "合并转发每层带上图片",
                "type": "bool",
                "hint": "开启后每层楼的图片跟着该层一起发出；关闭只给图片链接。视频放不进合并转发，楼层里始终给直链",
                "default": True,
            },
            "thread_forward_quote": {
                "description": "合并转发节点里显示引用块",
                "type": "bool",
                "hint": "开启后每个节点在层号标签后带一行「↩ 回复 @上一层：摘要」，只发一条聊天记录也能看清回复关系",
                "default": True,
            },
            "show_stats_footer": {
                "description": "在结果末尾显示互动数据",
                "type": "bool",
                "hint": "显示点赞、转发、回复、浏览量（卡片模式下控制卡片底部互动栏）",
                "default": True,
            },
            "onebot_enable_bubble": {
                "description": "允许 OneBot 直发引用气泡",
                "type": "bool",
                "default": False,
                "hint": "高级兼容开关：仅当平台是 aiocqhttp、thread_delivery=bubble "
                "且本项开启时，才调用协议端接口逐层发引用消息；其余情况自动回退合并转发",
            },
        },
    },
    "translate": {
        "type": "object",
        "description": "翻译与正文展示",
        "collapsed": True,
        "items": {
            "text_content_mode": {
                "description": "正文展示方式",
                "type": "string",
                "options": ["both", "original", "translation"],
                "labels": ["原文 + 译文", "只发原文", "只发译文"],
                "hint": "译文与原文一起发会让消息变长，可只保留一种。「只发译文」但没有译文时会自动退回原文",
                "default": "both",
            },
            "translate_mode": {
                "description": "翻译方式",
                "type": "string",
                "options": ["off", "auto", "fxtwitter", "llm"],
                "labels": ["关闭翻译", "自动（先免费后大模型）", "只用 FxTwitter 免费翻译", "只用大模型翻译"],
                "hint": "FxTwitter v2 自带翻译由 Grok 提供，免费、无需密钥、支持 25 种语言，优先用它",
                "default": "auto",
            },
            "translate_target_lang": {
                "description": "翻译目标语言",
                "type": "text",
                "hint": "如 zh-cn（简体）、zh-tw、en、ja、ko 等，也可写「中文」「日语」。临时切换用 /xt 翻译 <语言>",
                "default": "zh-cn",
            },
            "translate_provider_id": {
                "description": "回退翻译用的大模型",
                "type": "string",
                "_special": "select_provider",
                "hint": "FxTwitter 免费翻译不可用时的回退模型。留空 = "
                "自动用第一个可用的对话模型。推荐专用翻译小模型（如 openai/Hy-MT2-30B-A3B）",
                "default": "",
            },
            "translate_timeout": {
                "description": "大模型翻译超时（秒）",
                "type": "int",
                "hint": "超时则放弃翻译，不影响推文本体发送",
                "slider": {"min": 5, "max": 120, "step": 5},
                "default": 30,
            },
            "translate_llm_fallback": {
                "description": "允许回退到大模型翻译",
                "type": "bool",
                "hint": "关闭后 auto 模式等价于只用 FxTwitter 免费翻译",
                "default": True,
            },
            "translate_retry": {
                "description": "免费译文缺失时的重试次数",
                "type": "int",
                "hint": "FxTwitter "
                "自带译文是间歇性的（同一条推文有时给有时不给）。先重试几次把免费译文拿到手，仍拿不到才回退大模型，省额度。0 "
                "= 不重试",
                "slider": {"min": 0, "max": 3, "step": 1},
                "default": 2,
            },
            "translate_llm_min_chars": {
                "description": "短文本不调用大模型的阈值",
                "type": "int",
                "hint": "去掉 @提及、链接、表情后有效字符少于该值就不调用大模型（如「@某人 ❤️」这类）。0 = 不限制",
                "slider": {"min": 0, "max": 50, "step": 1},
                "default": 4,
            },
        },
    },
    "render": {
        "type": "object",
        "description": "卡片样式与渲染服务",
        "collapsed": True,
        "items": {
            "card_theme": {
                "description": "卡片主题",
                "type": "string",
                "options": ["auto", "light", "dark"],
                "labels": ["自动（按下方时段切换）", "浅色（白天）", "深色（黑夜）"],
                "hint": "X 风格卡片的配色。选「自动」时按下面两个小时数切换深色 / 浅色",
                "default": "auto",
            },
            "card_dark_start_hour": {
                "description": "自动模式下几点开始用深色",
                "type": "int",
                "hint": "0-23 小时。默认 19 点之后用深色主题",
                "slider": {"min": 0, "max": 23, "step": 1},
                "default": 19,
            },
            "card_dark_end_hour": {
                "description": "自动模式下几点恢复浅色",
                "type": "int",
                "hint": "0-23 小时。默认次日 7 点起恢复浅色（起始小时大于结束小时表示跨夜，如 19 → 7）",
                "slider": {"min": 0, "max": 23, "step": 1},
                "default": 7,
            },
            "render_backend": {
                "description": "卡片渲染后端",
                "type": "string",
                "default": "pillow",
                "options": ["pillow", "t2i", "auto"],
                "labels": ["本地 Pillow 绘制（推荐）", "自定义 t2i 服务", "优先 t2i，失败回退本地"],
                "hint": "pillow：纯本地离线绘制，不依赖任何外部渲染服务；t2i：使用下方自填的 t2i "
                "服务；auto：优先尝试已填写的 t2i 端点，失败按熔断回退 Pillow",
            },
            "t2i_custom_endpoint": {
                "description": "自定义 t2i 服务地址",
                "type": "text",
                "default": "",
                "hint": "例如 http://127.0.0.1:8999 或 "
                "https://你的域名。留空则永远不请求任何外部渲染服务。支持本机/局域网地址（仅此处管理员显式配置的地址放行内网）",
            },
            "t2i_protocol": {
                "description": "t2i 接口协议",
                "type": "string",
                "default": "auto",
                "options": ["auto", "official", "raw_html"],
                "labels": [
                    "自动探测（推荐）",
                    "AstrBot 官方协议（/generate）",
                    "通用 HTML 渲染（本地渲染模板后 POST）",
                ],
                "hint": "auto 会在首次请求或自检时自动识别端点支持的协议并记住结果",
            },
            "t2i_timeout": {
                "description": "t2i 服务请求超时（秒）",
                "type": "int",
                "default": 15,
                "slider": {"min": 5, "max": 60, "step": 5},
                "hint": "超时后按配置自动回退到本地 Pillow 绘制",
            },
            "render_fallback_to_pillow": {
                "description": "t2i 失败时回退本地 Pillow",
                "type": "bool",
                "default": True,
                "hint": "开启后，自定义 t2i 服务超时或报错时自动用本地 Pillow 绘制卡片，保证消息一定发得出去",
            },
            "card_inline_media": {
                "description": "卡片内嵌媒体缩略图",
                "type": "bool",
                "default": True,
                "hint": "开启后卡片内会直接绘制推文媒体缩略图（默认开启以还原 X "
                "原生界面）；关闭则卡片只放文字，图片与视频按原顺序另发",
            },
            "card_font_path": {
                "description": "自定义卡片字体文件路径",
                "type": "text",
                "default": "",
                "hint": "选填，指向 .ttf / .ttc / .otf 字体文件；留空自动查找微软雅黑 / PingFang / Noto Sans CJK",
            },
        },
    },
    "search": {
        "type": "object",
        "description": "搜索与个人主页",
        "collapsed": True,
        "items": {
            "search_enabled": {
                "description": "启用 X 搜索",
                "type": "bool",
                "hint": "开启后可用 /xt 搜索 <关键词> 与 LLM 工具 search_x_posts",
                "default": True,
            },
            "search_accounts": {
                "description": "搜索账号列表",
                "type": "list",
                "hint": "要检索哪些账号（如 elonmusk、OpenAI）。留空即按关键词自动匹配相关账号（FxTwitter "
                "/2/typeahead），无需手动配置",
                "default": [],
            },
            "search_account_limit": {
                "description": "单次搜索最多查询几个账号",
                "type": "int",
                "hint": "自动匹配与配置的账号列表共用这一个上限，数值越大越慢，建议 3-5",
                "slider": {"min": 1, "max": 10, "step": 1},
                "default": 5,
            },
            "search_count": {
                "description": "单次搜索最多返回条数",
                "type": "int",
                "hint": "默认 3 条，最多 5 条（超出会被夹到 5）",
                "slider": {"min": 1, "max": 5, "step": 1},
                "default": 3,
            },
            "search_delivery": {
                "description": "搜索结果的发送方式",
                "type": "string",
                "options": ["forward", "text", "image"],
                "labels": ["合并转发（每条一个节点）", "一条纯文本", "X 风格卡片图片"],
                "hint": "forward：一条合并转发，点开是气泡列表（仅 aiocqhttp "
                "支持，其它平台自动回退纯文本）。image：渲染成 X 风格卡片图（失败自动回退）",
                "default": "forward",
            },
            "search_translate": {
                "description": "搜索结果补译文",
                "type": "bool",
                "hint": "开启后逐条补译文：先调 FxTwitter "
                "单推文接口拿免费译文（时间线接口本身不返回译文），拿不到再按「允许回退大模型翻译」决定。默认关闭",
                "default": False,
            },
            "search_translate_concurrency": {
                "description": "搜索补译文的并发上限",
                "type": "int",
                "hint": "同时请求多少条结果补译文，越大越快但越容易触发限速，建议 2-4",
                "slider": {"min": 1, "max": 10, "step": 1},
                "default": 3,
            },
            "search_max_age_hours": {
                "description": "只搜索最近多少小时内的推文",
                "type": "int",
                "hint": "0 表示不限制时间",
                "slider": {"min": 0, "max": 168, "step": 1},
                "default": 0,
            },
            "search_with_replies": {
                "description": "搜索时包含回复",
                "type": "bool",
                "hint": "关闭后只保留账号主动发布的推文，过滤掉以 @ 开头的回复",
                "default": True,
            },
            "search_include_media": {
                "description": "搜索结果附带媒体链接",
                "type": "bool",
                "hint": "开启后结果里带上图片 / 视频直链（不下载）",
                "default": True,
            },
            "search_required_keywords": {
                "description": "搜索白名单关键词",
                "type": "list",
                "hint": "留空表示不限制；填了以后只有命中这些关键词之一的推文才会返回",
                "default": [],
            },
            "profile_enabled": {
                "description": "解析 X 个人主页链接",
                "type": "bool",
                "hint": "开启后 https://x.com/某人 会被解析成账号资料（昵称、简介、粉丝数、加入时间、最近推文）",
                "default": True,
            },
            "profile_delivery": {
                "description": "主页的发送方式",
                "type": "string",
                "options": ["card", "text"],
                "labels": ["X 风格主页卡片", "纯文字资料卡"],
                "hint": "card：渲染成一张 X 风格主页卡片（横幅 / 大头像 / 简介 / 位置网站加入时间 / 关注数 / "
                "最近推文），配色跟随上面的「卡片主题」。text：旧的纯文字资料卡 + 头像图 + 推文清单",
                "default": "card",
            },
            "profile_post_count": {
                "description": "主页附带最近推文条数",
                "type": "int",
                "hint": "设为 0 则只发账号资料",
                "slider": {"min": 0, "max": 10, "step": 1},
                "default": 3,
            },
        },
    },
}


LEGACY_TO_GROUP: dict[str, str] = {
    "enabled": "basic.enabled",
    "disabled_sessions": "basic.disabled_sessions",
    "cooldown_seconds": "basic.cooldown_seconds",
    "emoji_reply": "basic.emoji_reply",
    "emoji_id": "basic.emoji_id",
    "send_error_hint": "basic.send_error_hint",
    "cache_dir": "basic.cache_dir",
    "cache_max_files": "basic.cache_max_files",
    "cache_cleanup_interval": "basic.cache_cleanup_interval",
    "block_sensitive": "basic.block_sensitive",
    "blocked_keywords": "basic.blocked_keywords",
    "blocked_authors": "basic.blocked_authors",
    "proxy": "network.proxy",
    "request_timeout": "network.request_timeout",
    "total_timeout": "network.total_timeout",
    "parse_source_order": "network.parse_source_order",
    "enable_mirror_sources": "network.enable_mirror_sources",
    "mirror_fx_instances": "network.mirror_fx_instances",
    "tweet_delivery": "delivery.tweet_delivery",
    "send_images": "delivery.send_images",
    "send_videos": "delivery.send_videos",
    "image_size": "delivery.image_size",
    "max_images": "delivery.max_images",
    "max_image_size": "delivery.max_image_size",
    "max_video_size": "delivery.max_video_size",
    "download_timeout": "delivery.download_timeout",
    "yt_dlp_path": "delivery.yt_dlp_path",
    "cookie_file": "delivery.cookie_file",
    "thread_split": "delivery.thread_split",
    "thread_chain_depth": "delivery.thread_chain_depth",
    "thread_delivery": "delivery.thread_delivery",
    "thread_merge_min_nodes": "delivery.thread_merge_min_nodes",
    "thread_merge_media": "delivery.thread_merge_media",
    "thread_forward_quote": "delivery.thread_forward_quote",
    "show_stats_footer": "delivery.show_stats_footer",
    "text_content_mode": "translate.text_content_mode",
    "translate_mode": "translate.translate_mode",
    "translate_target_lang": "translate.translate_target_lang",
    "translate_provider_id": "translate.translate_provider_id",
    "translate_timeout": "translate.translate_timeout",
    "translate_llm_fallback": "translate.translate_llm_fallback",
    "translate_retry": "translate.translate_retry",
    "translate_llm_min_chars": "translate.translate_llm_min_chars",
    "card_theme": "render.card_theme",
    "card_dark_start_hour": "render.card_dark_start_hour",
    "card_dark_end_hour": "render.card_dark_end_hour",
    "search_enabled": "search.search_enabled",
    "search_accounts": "search.search_accounts",
    "search_account_limit": "search.search_account_limit",
    "search_count": "search.search_count",
    "search_delivery": "search.search_delivery",
    "search_translate": "search.search_translate",
    "search_translate_concurrency": "search.search_translate_concurrency",
    "search_max_age_hours": "search.search_max_age_hours",
    "search_with_replies": "search.search_with_replies",
    "search_include_media": "search.search_include_media",
    "search_required_keywords": "search.search_required_keywords",
    "profile_enabled": "search.profile_enabled",
    "profile_delivery": "search.profile_delivery",
    "profile_post_count": "search.profile_post_count",
}


def _iter_schema_defaults() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for gk, gv in SCHEMA_SPEC.items():
        for sk, sv in gv["items"].items():
            out[f"{gk}.{sk}"] = sv.get("default")
    return out


def legacy_keys_flat() -> set[str]:
    return set(LEGACY_TO_GROUP.keys())


def clamp_value(key_path: str, value: Any, default: Any) -> Any:
    """按 schema 的类型、options 与 slider 范围夹取用户配置，非法值回退默认值。"""
    parts = key_path.split(".")
    spec = SCHEMA_SPEC.get(parts[0], {}).get("items", {}).get(parts[1]) if len(parts) == 2 else None
    if not spec:
        return default if value is None else value
    t = spec.get("type")
    try:
        if t == "bool":
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                if value.strip().lower() in ("true", "1", "yes", "on"):
                    return True
                if value.strip().lower() in ("false", "0", "no", "off"):
                    return False
            return bool(value)
        if t == "int":
            v = int(value)
            slider = spec.get("slider") or {}
            if "min" in slider:
                v = max(int(slider["min"]), v)
            if "max" in slider:
                v = min(int(slider["max"]), v)
            return v
        if t in ("string", "text"):
            v = str(value if value is not None else "").strip()
            opts = spec.get("options")
            if opts and v not in opts:
                return default
            return v
        if t == "list":
            if isinstance(value, str):
                return [x.strip() for x in value.replace("\r\n", "\n").split("\n") if x.strip()]
            if isinstance(value, (list, tuple, set)):
                out: list[str] = []
                for item in value:
                    s = str(item).strip()
                    if s and s not in out:
                        out.append(s)
                return out
            return list(default or [])
    except Exception:
        return default
    return default if value is None else value


@dataclass
class GroupView:
    """轻量分组属性视图：支持 cfg.basic.enabled 与 cfg.basic["enabled"] 两种访问方式。"""

    _values: dict[str, Any]

    def __getattr__(self, name: str) -> Any:
        try:
            return self._values[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __getitem__(self, name: str) -> Any:
        return self._values[name]

    def get(self, name: str, default: Any = None) -> Any:
        return self._values.get(name, default)

    def to_dict(self) -> dict[str, Any]:
        return dict(self._values)


@dataclass
class AppConfig:
    """强类型配置门面（按 6 个分组访问）。"""

    basic: GroupView
    network: GroupView
    delivery: GroupView
    translate: GroupView
    render: GroupView
    search: GroupView
    _raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_mapping(cls, config: Any) -> "AppConfig":
        """从 AstrBot 传入的 config 字典构造；若含旧平铺键（迁移失败兜底）也一并识别。"""
        raw = dict(config or {}) if isinstance(config, dict) else {}
        defaults = _iter_schema_defaults()
        resolved: dict[str, dict[str, Any]] = {gk: {} for gk in SCHEMA_SPEC}
        for key_path, dflt in defaults.items():
            gk, sk = key_path.split(".")
            group_obj = raw.get(gk)
            if isinstance(group_obj, dict) and sk in group_obj and group_obj[sk] is not None:
                val = group_obj[sk]
            elif sk in raw and raw[sk] is not None:
                val = raw[sk]
            else:
                val = dflt
            resolved[gk][sk] = clamp_value(key_path, val, dflt)

        resolved["translate"]["translate_target_lang"] = normalize_translate_lang(
            resolved["translate"].get("translate_target_lang") or "zh-cn"
        )
        return cls(
            basic=GroupView(resolved["basic"]),
            network=GroupView(resolved["network"]),
            delivery=GroupView(resolved["delivery"]),
            translate=GroupView(resolved["translate"]),
            render=GroupView(resolved["render"]),
            search=GroupView(resolved["search"]),
            _raw=raw,
        )

    @property
    def proxy(self) -> str:
        return self.network.proxy

    @property
    def enabled(self) -> bool:
        return self.basic.enabled

    @property
    def total_timeout(self) -> float:
        return float(self.network.total_timeout)

    @property
    def cooldown_seconds(self) -> int:
        return self.basic.cooldown_seconds

    @property
    def max_images(self) -> int:
        return self.delivery.max_images

    @property
    def image_size(self) -> str:
        return self.delivery.image_size

    @property
    def send_images(self) -> bool:
        return self.delivery.send_images

    @property
    def send_videos(self) -> bool:
        return self.delivery.send_videos

    @property
    def tweet_delivery(self) -> str:
        return self.delivery.tweet_delivery

    @property
    def thread_delivery(self) -> str:
        return self.delivery.thread_delivery

    @property
    def text_content_mode(self) -> str:
        return self.translate.text_content_mode

    @property
    def translate_mode(self) -> str:
        return self.translate.translate_mode

    @property
    def translate_target_lang(self) -> str:
        return self.translate.translate_target_lang


def _locate_config_path(plugin_name: str = PLUGIN_NAME, config_dir: Path | None = None) -> Path:
    base = Path(config_dir) if config_dir is not None else astrbot_config_dir()
    return base / f"{plugin_name}_config.json"


def _plugin_data_root(plugin_name: str = PLUGIN_NAME, data_dir: Path | None = None) -> Path:
    base = Path(data_dir) if data_dir is not None else astrbot_data_dir()
    return base / "plugin_data" / plugin_name


def migrate_config_dict(raw: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """纯函数：把旧平铺配置字典转换为分组字典，返回 (新字典, 变更说明列表)。

    合并优先级：已存在的分组子键 > 旧平铺键 > schema 默认值。
    """
    legacy_flat = legacy_keys_flat()
    out = {k: v for k, v in raw.items() if k not in legacy_flat and k not in DEPRECATED_LEGACY_KEYS}
    changes: list[str] = []
    for gk, gv in SCHEMA_SPEC.items():
        group: dict[str, Any] = dict(raw.get(gk)) if isinstance(raw.get(gk), dict) else {}
        for sk, spec in gv["items"].items():
            dflt = spec.get("default")
            path_key = f"{gk}.{sk}"
            if sk in group and group[sk] is not None:
                group[sk] = clamp_value(path_key, group[sk], dflt)
            elif sk in raw and raw[sk] is not None:
                group[sk] = clamp_value(path_key, raw[sk], dflt)
                changes.append(f"{sk} -> {path_key}")
            else:
                group[sk] = dflt
        ordered = {sk: group[sk] for sk in gv["items"] if sk in group}
        for extra_k, extra_v in group.items():
            if extra_k not in ordered:
                ordered[extra_k] = extra_v
        out[gk] = ordered
    for dk in DEPRECATED_LEGACY_KEYS:
        if dk in raw:
            changes.append(f"{dk} 已废弃（改用分组折叠面板）")
    return out, changes


def migrate_legacy_config_file(
    *,
    config_path: Path | None = None,
    backup_dir: Path | None = None,
    plugin_name: str = PLUGIN_NAME,
    max_backups: int = 5,
) -> dict[str, Any]:
    """导入期幂等迁移钩子。返回统计信息 dict（绝不抛异常阻断插件 import）。"""
    result = {"migrated": False, "changed": 0, "backup": "", "error": ""}
    try:
        path = Path(config_path) if config_path is not None else _locate_config_path(plugin_name)
        if not path.exists() or not path.is_file():
            return result
        raw_bytes = path.read_bytes()
        try:
            raw = json.loads(raw_bytes.decode("utf-8-sig"))
        except Exception as exc:
            result["error"] = f"JSON 解析失败，已保留原文件不动：{type(exc).__name__}"
            return result
        if not isinstance(raw, dict):
            result["error"] = "配置文件根节点不是 JSON 对象，已跳过"
            return result

        migrated, changes = migrate_config_dict(raw)
        if migrated == raw and not any(k in raw for k in legacy_keys_flat()):
            return result

        bdir = Path(backup_dir) if backup_dir is not None else _plugin_data_root(plugin_name) / "config_backups"
        bdir.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        bpath = bdir / f"config_pre_v2_{ts}_{int(time.time() * 1000) % 100000:05d}.json"
        bpath.write_bytes(raw_bytes)
        result["backup"] = str(bpath)

        ordered_out = {gk: migrated[gk] for gk in SCHEMA_SPEC}
        for k, v in migrated.items():
            if k not in ordered_out:
                ordered_out[k] = v
        tmp = path.with_name(path.name + ".v2tmp")
        tmp.write_text(json.dumps(ordered_out, ensure_ascii=False, indent=4) + "\n", encoding="utf-8")
        os.replace(tmp, path)

        try:
            backups = sorted(bdir.glob("config_pre_v2_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in backups[max(1, max_backups) :]:
                old.unlink(missing_ok=True)
        except Exception:
            pass

        result["migrated"] = True
        result["changed"] = len(changes)
    except Exception as exc:  # pragma: no cover
        result["error"] = f"迁移异常（已跳过，未阻断插件加载）：{type(exc).__name__}"
    return result


__all__ = [
    "SCHEMA_SPEC",
    "LEGACY_TO_GROUP",
    "DEPRECATED_LEGACY_KEYS",
    "AppConfig",
    "GroupView",
    "migrate_config_dict",
    "migrate_legacy_config_file",
    "clamp_value",
    "legacy_keys_flat",
]
