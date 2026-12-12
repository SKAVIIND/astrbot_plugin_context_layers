# 上下文分层（Context Layers）

把三件容易互相打架的事收进一个插件：

1. **单 @ 提示词覆盖**
2. **图片占位替换**
3. **历史 / 当前消息分层**

目标：让主模型分清“背景上下文”和“当前要回复的消息”，减少它回应最旧消息、或者只看到 `[图片]` / `[Image]` 占位符。

## 1. 单 @ 提示词

AstrBot 核心在“只有一个 @”时会先回一句，然后等待 60 秒下一条内容。

本插件用更高优先级接管这条路径，把提示词改成：

```text
{sender} 艾特了你，但是没有说话，请你按照上下文自然响应。
不要机械地询问对方想聊什么，也不要提到“用户没有输入内容”这件事。
只输出要回复用户的内容。
```

`{sender}` 会替换成发送者昵称。

仍然保留核心行为：

- `empty_mention_waiting=true` 时才等待
- `empty_mention_waiting_need_reply=true` 时才先回一句
- 60 秒内用户发下一条内容，会重新入队继续处理

## 2. 图片占位替换

在 `on_llm_request` 最后执行，读取已经生成的：

```text
<image_caption>...</image_caption>
[Image Caption in quoted message]: ...
[Image Caption: ...]
```

然后把请求里的：

```text
[图片]
[Image]
[图片(未识别)]
[历史图片：已省略原始图像，仅保留占位符]
```

替换成：

```text
[图片: 描述]
[引用图片: 描述]
[历史图片]
```

没有描述时使用固定文本（默认 `内容不可用`），避免主模型看到裸占位符。

替换范围：

- `req.prompt`
- `req.extra_user_content_parts`（包括 `<Quoted Message>`）
- `req.contexts`（历史上下文）

不会改写 `event.message_str` / `message_obj.message`，避免影响历史持久化。

## 3. 历史 / 当前消息分层

把群聊上下文块包成：

```text
<background_context count="N">
历史上下文共 N 条
...
</background_context>
```

`count` 和“历史上下文共 N 条”由插件自动统计。

并在请求末尾追加：

```text
<current_message>
当前用户消息
</current_message>

<instruction>
请根据以上上下文和当前消息自然回复。
</instruction>
```

不再强制“不要回应旧消息”或“只回复 current_message”；模型可以自然参考背景。

只在群聊或存在群聊上下文时启用，私聊不会重复当前消息。

## 配置

```text
基础
单 @ 提示词
历史分层
图片占位替换
```

## 注意

- 本插件不自己识图；图片描述来自 `Force Image Caption`、AstrBot 核心引用图片转述等已有链路。
- 如果引用图片没有被上游转述，本插件只能写成 `[引用图片: 内容不可用]`，不会凭空编造。
- 历史图片目前使用固定 `[历史图片]` 标记；如果要让历史图片也带描述，需要再做图片注册表。
