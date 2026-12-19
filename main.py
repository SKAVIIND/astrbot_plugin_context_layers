"""上下文分层：单 @ 提示词、图片占位替换、历史/当前消息分层。"""
from __future__ import annotations

import copy
import json
import re
from sys import maxsize
from typing import Any, Dict, List, Optional

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import At, Plain
from astrbot.api.star import Context, Star, register

try:
    from astrbot.core.agent.message import TextPart
except Exception:  # pragma: no cover
    TextPart = None  # type: ignore[assignment]

try:
    from astrbot.core.utils.session_waiter import SessionController, session_waiter
except Exception:  # pragma: no cover
    SessionController = Any  # type: ignore[assignment]
    session_waiter = None  # type: ignore[assignment]


CAPTION_RE = re.compile(r"<image_caption>(.*?)</image_caption>", re.I | re.S)
QUOTE_CAPTION_RE = re.compile(
    r"\[Image Caption in quoted message\]:\s*(.+)", re.I
)
IMAGE_CAPTION_RE = re.compile(r"\[Image Caption:\s*(.*?)\]", re.I | re.S)
PROTECTED_RE = re.compile(
    r"(<image_caption>.*?</image_caption>|<runtime_hint>.*?</runtime_hint>)",
    re.I | re.S,
)
PLACEHOLDER_RE = re.compile(
    r"\[(?:图片(?:\(未识别\)|（未识别）)?|Image(?:\s*\(unrecognized\))?|历史图片：[^\]]*)\]",
    re.I,
)
HISTORY_LINE_RE = re.compile(r"^\s*\[[^\]\n]+/\d{1,2}:\d{2}:\d{2}\]:", re.M)
GROUP_CONTEXT_BLOCK_RE = re.compile(
    r"<system_reminder>\s*You are in a group chat\.\s*"
    r"Belows are group chat context after your last reply:.*?"
    r"---\s*END CONTEXT\s*---\s*</system_reminder>",
    re.I | re.S,
)
BACKGROUND_CONTEXT_BLOCK_RE = re.compile(
    r"<background_context[^>]*>.*?---\s*BEGIN CONTEXT\s*---.*?"
    r"---\s*END CONTEXT\s*---.*?</background_context>",
    re.I | re.S,
)
BEGIN_CONTEXT_RE = re.compile(r"---\s*BEGIN CONTEXT\s*---", re.I)
END_CONTEXT_RE = re.compile(r"---\s*END CONTEXT\s*---", re.I)
CONTEXT_LINE_RE = re.compile(
    r"^\s*\[[^\]\n]+/\d{1,2}:\d{2}:\d{2}\]:\s*(.*)$"
)
DEFAULT_EMPTY_MENTION_PROMPT = (
    "{sender} 艾特了你，但是没有说话，请你按照上下文自然响应。"
    "不要机械地询问对方想聊什么，也不要提到“用户没有输入内容”这件事。"
    "只输出要回复用户的内容。"
)
DEFAULT_LAYER_INSTRUCTION = "请根据以上上下文和当前消息自然回复。"


@register(
    "astrbot_plugin_context_layers",
    "SKAVIIND",
    "单@提示词、图片占位替换、历史/当前消息分层",
    "0.1.0",
)
class ContextLayersPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config or {}

    async def initialize(self):
        logger.info(
            "[context-layers] 已加载 | 单@=%s 分层=%s 图片=%s",
            self._cfg_bool("empty_mention", "enabled", True),
            self._cfg_bool("layering", "enabled", True),
            self._cfg_bool("images", "enabled", True),
        )

    async def terminate(self):
        logger.info("[context-layers] 已卸载")

    def _cfg(self, section: str, key: str, default: Any = None) -> Any:
        block = self.config.get(section)
        if isinstance(block, dict) and key in block:
            value = block.get(key)
            return default if value is None else value
        value = self.config.get(key, default)
        return default if value is None else value

    def _cfg_bool(self, section: str, key: str, default: bool) -> bool:
        value = self._cfg(section, key, default)
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on", "是", "开")
        return bool(value)

    # ------------------------------------------------------------------
    # 单 @ 提示词覆盖
    # ------------------------------------------------------------------
    @filter.event_message_type(filter.EventMessageType.ALL, priority=maxsize)
    async def handle_empty_mention_override(self, event: AstrMessageEvent):
        """优先于 AstrBot 核心的单 @ 处理器；只处理单 @ / 唤醒前缀。"""
        if not self._cfg_bool("basic", "enabled", True):
            return
        if not self._cfg_bool("empty_mention", "enabled", True):
            return

        try:
            messages = event.get_messages()
            cfg = self.context.get_config(umo=event.unified_msg_origin)
            p_settings = cfg["platform_settings"]
            wake_prefix = cfg.get("wake_prefix", [])
            if len(messages) != 1:
                return

            is_empty_mention = (
                isinstance(messages[0], At)
                and str(messages[0].qq) == str(event.get_self_id())
                and p_settings.get("empty_mention_waiting", True)
            )
            is_wake_prefix_only = (
                isinstance(messages[0], Plain)
                and messages[0].text.strip() in wake_prefix
            )
            if not (is_empty_mention or is_wake_prefix_only):
                return

            if p_settings.get("empty_mention_waiting_need_reply", True):
                try:
                    curr_cid = await self.context.conversation_manager.get_curr_conversation_id(
                        event.unified_msg_origin
                    )
                    conversation = None
                    if curr_cid:
                        conversation = await self.context.conversation_manager.get_conversation(
                            event.unified_msg_origin,
                            curr_cid,
                        )
                    else:
                        curr_cid = await self.context.conversation_manager.new_conversation(
                            event.unified_msg_origin,
                            platform_id=event.get_platform_id(),
                        )

                    sender = (
                        str(event.get_sender_name() or "").strip()
                        or str(event.get_sender_id() or "").strip()
                        or "对方"
                    )
                    template = str(
                        self._cfg(
                            "empty_mention",
                            "prompt",
                            DEFAULT_EMPTY_MENTION_PROMPT,
                        )
                        or DEFAULT_EMPTY_MENTION_PROMPT
                    )
                    prompt = template.replace("{sender}", sender)
                    yield event.request_llm(
                        prompt=prompt,
                        session_id=curr_cid,
                        contexts=[],
                        system_prompt="",
                        conversation=conversation,
                    )
                except Exception as exc:
                    logger.error(f"[context-layers] empty mention request failed: {exc}")
                    yield event.plain_result("想要问什么呢？😄")

            if session_waiter is None:
                event.stop_event()
                return

            @session_waiter(60)
            async def empty_mention_waiter(
                controller: SessionController,
                event: AstrMessageEvent,
            ) -> None:
                if not event.message_str or not event.message_str.strip():
                    return
                event.message_obj.message.insert(
                    0,
                    At(qq=event.get_self_id(), name=event.get_self_id()),
                )
                new_event = copy.copy(event)
                self.context.get_event_queue().put_nowait(new_event)
                event.stop_event()
                controller.stop()

            try:
                await empty_mention_waiter(event)
            except TimeoutError:
                pass
            except Exception as exc:
                yield event.plain_result("发生错误，请联系管理员: " + str(exc))
            finally:
                event.stop_event()
        except Exception as exc:
            logger.error(f"[context-layers] handle_empty_mention error: {exc}")

    # ------------------------------------------------------------------
    # LLM 请求：图片占位替换 + 历史分层
    # ------------------------------------------------------------------
    @filter.on_llm_request(priority=-1000000)
    async def on_llm_request(self, event: AstrMessageEvent, req: Any):
        if not self._cfg_bool("basic", "enabled", True):
            return

        if self._cfg_bool("layering", "enabled", True) and self._cfg_bool(
            "layering", "strip_history_context", True
        ):
            self._strip_history_group_contexts(req)

        captions = (
            self._collect_captions(req)
            if self._cfg_bool("images", "enabled", True)
            else ([], [])
        )

        if self._cfg_bool("images", "enabled", True):
            self._replace_request_placeholders(req, captions[0], captions[1])

        if self._cfg_bool("layering", "enabled", True):
            self._apply_layering(event, req)

    def _collect_captions(self, req: Any) -> tuple[List[str], List[str]]:
        current: List[str] = []
        quoted: List[str] = []

        prompt = getattr(req, "prompt", None)
        if isinstance(prompt, str) and prompt:
            current.extend(
                match.strip()
                for match in CAPTION_RE.findall(prompt)
                if isinstance(match, str) and match.strip()
            )

        for part in getattr(req, "extra_user_content_parts", None) or []:
            text = self._part_text(part)
            if not text:
                continue
            is_quoted = (
                "<Quoted Message>" in text
                or "引用消息" in text
                or "Quote(" in text
            )
            target = quoted if is_quoted else current
            target.extend(
                match.strip()
                for match in CAPTION_RE.findall(text)
                if isinstance(match, str) and match.strip()
            )
            target.extend(
                match.strip()
                for match in IMAGE_CAPTION_RE.findall(text)
                if isinstance(match, str) and match.strip()
            )
            quoted.extend(
                match.strip()
                for match in QUOTE_CAPTION_RE.findall(text)
                if isinstance(match, str) and match.strip()
            )

        return list(dict.fromkeys(current)), list(dict.fromkeys(quoted))

    @staticmethod
    def _part_text(part: Any) -> str:
        if part is None:
            return ""
        if isinstance(part, dict):
            value = part.get("text")
            return value if isinstance(value, str) else ""
        value = getattr(part, "text", None)
        return value if isinstance(value, str) else ""

    def _replace_request_placeholders(
        self,
        req: Any,
        current_captions: List[str],
        quoted_captions: List[str],
    ) -> None:
        missing = str(
            self._cfg("images", "missing_text", "内容不可用") or "内容不可用"
        ).strip()
        history_text = str(
            self._cfg("images", "history_text", "历史图片") or "历史图片"
        ).strip()
        current_cursor = [0]
        quoted_cursor = [0]

        def replace_text(text: str, *, quoted: bool, history: bool) -> str:
            if not isinstance(text, str) or not text:
                return text

            def replace_segment(segment: str) -> str:
                if not PLACEHOLDER_RE.search(segment):
                    return segment
                label = "引用图片" if quoted else "图片"

                def repl(match: re.Match[str]) -> str:
                    placeholder = match.group(0)
                    if history or "历史图片" in placeholder:
                        return f"[{history_text}]" if history_text else "[历史图片]"
                    captions = quoted_captions if quoted else current_captions
                    cursor = quoted_cursor if quoted else current_cursor
                    if cursor[0] < len(captions):
                        caption = captions[cursor[0]]
                        cursor[0] += 1
                        return f"[{label}: {caption}]"
                    return f"[{label}: {missing}]"

                return PLACEHOLDER_RE.sub(repl, segment)

            parts = PROTECTED_RE.split(text)
            out: List[str] = []
            for part in parts:
                if PROTECTED_RE.fullmatch(part):
                    out.append(part)
                else:
                    out.append(replace_segment(part))
            return "".join(out)

        if self._cfg_bool("images", "replace_current", True):
            prompt = getattr(req, "prompt", None)
            if isinstance(prompt, str) and prompt:
                req.prompt = replace_text(prompt, quoted=False, history=False)

        parts = getattr(req, "extra_user_content_parts", None)
        if isinstance(parts, list):
            for part in parts:
                text = self._part_text(part)
                if not text:
                    continue
                quoted = "<Quoted Message>" in text or "引用消息" in text or "Quote(" in text
                if quoted and not self._cfg_bool("images", "replace_quoted", True):
                    continue
                if not quoted and not self._cfg_bool("images", "replace_current", True):
                    continue
                new_text = replace_text(text, quoted=quoted, history=False)
                if new_text == text:
                    continue
                try:
                    if isinstance(part, dict):
                        part["text"] = new_text
                    else:
                        part.text = new_text
                except Exception:
                    logger.debug("[context-layers] 更新 content part 失败", exc_info=True)

        if self._cfg_bool("images", "replace_history", True):
            contexts = getattr(req, "contexts", None)
            processed = self._process_contexts(contexts, replace_text)
            if processed is not None:
                try:
                    req.contexts = processed
                except Exception:
                    logger.debug("[context-layers] 更新 req.contexts 失败", exc_info=True)

    def _process_contexts(self, value: Any, replace_text: Any) -> Any:
        if isinstance(value, str):
            return replace_text(value, quoted=False, history=True)
        if isinstance(value, list):
            return [self._process_contexts(item, replace_text) for item in value]
        if isinstance(value, dict):
            result: Dict[str, Any] = {}
            for key, item in value.items():
                if key in ("text", "content"):
                    result[key] = self._process_contexts(item, replace_text)
                else:
                    result[key] = item
            return result
        return value

    @staticmethod
    def _strip_group_context_text(text: str) -> str:
        if not isinstance(text, str) or "BEGIN CONTEXT" not in text:
            return text
        cleaned = BACKGROUND_CONTEXT_BLOCK_RE.sub("", text)
        cleaned = GROUP_CONTEXT_BLOCK_RE.sub("", cleaned)
        if cleaned == text:
            # 兜底：只有 BEGIN/END 但没有标准 system_reminder 外壳。
            cleaned = re.sub(
                r"<system_reminder>[^<]*Belows are group chat context.*?"
                r"---\s*END CONTEXT\s*---\s*</system_reminder>",
                "",
                cleaned,
                flags=re.I | re.S,
            )
        if cleaned == text:
            return text
        return re.sub(r"\n{3,}", "\n\n", cleaned).strip()

    def _strip_history_group_contexts(self, req: Any) -> None:
        contexts = getattr(req, "contexts", None)
        if contexts is None:
            return
        processed = self._strip_contexts(contexts)
        try:
            req.contexts = processed
        except Exception:
            logger.debug("[context-layers] 清理历史群聊上下文失败", exc_info=True)

    def _strip_contexts(self, value: Any) -> Any:
        if isinstance(value, str):
            return self._strip_group_context_text(value)
        if isinstance(value, list):
            result_list = []
            for item in value:
                processed = self._strip_contexts(item)
                if isinstance(processed, dict):
                    if (
                        processed.get("type") == "text"
                        and processed.get("text") == ""
                    ):
                        continue
                result_list.append(processed)
            return result_list
        if isinstance(value, dict):
            result: Dict[str, Any] = {}
            for key, item in value.items():
                if key in ("text", "content"):
                    result[key] = self._strip_contexts(item)
                else:
                    result[key] = item
            return result
        return value

    @staticmethod
    def _mark_part_temp(part: Any) -> None:
        if isinstance(part, dict):
            part["_no_save"] = True
            return
        marker = getattr(part, "mark_as_temp", None)
        if callable(marker):
            marker()

    @staticmethod
    def _drop_duplicate_current_line(text: str, current: str) -> str:
        current_norm = " ".join((current or "").split())
        if not current_norm or not BEGIN_CONTEXT_RE.search(text):
            return text
        lines = text.splitlines()
        end_idx = None
        for idx in range(len(lines) - 1, -1, -1):
            if END_CONTEXT_RE.search(lines[idx]):
                end_idx = idx
                break
        if end_idx is None:
            return text
        last_idx = None
        for idx in range(end_idx - 1, -1, -1):
            line = lines[idx]
            if BEGIN_CONTEXT_RE.search(line) or "Belows are group chat" in line:
                break
            match = CONTEXT_LINE_RE.match(line)
            if match:
                last_idx = idx
                break
        if last_idx is None:
            return text
        content = " ".join(CONTEXT_LINE_RE.match(lines[last_idx]).group(1).split())
        if content == current_norm or content.endswith(current_norm):
            del lines[last_idx]
            return "\n".join(lines)
        return text

    def _count_history(self, text: str, req: Any) -> int:
        count = len(HISTORY_LINE_RE.findall(text or ""))
        if count:
            return count
        contexts = getattr(req, "contexts", None)
        if isinstance(contexts, list):
            return sum(
                1
                for item in contexts
                if isinstance(item, dict)
                and str(item.get("role", "")).lower() in ("user", "assistant")
            )
        return 0

    def _apply_layering(self, event: AstrMessageEvent, req: Any) -> None:
        try:
            is_group = bool(event.get_group_id())
        except Exception:
            is_group = False

        instruction = str(
            self._cfg("layering", "instruction", DEFAULT_LAYER_INSTRUCTION)
            or DEFAULT_LAYER_INSTRUCTION
        ).strip()
        repeat = self._cfg_bool("layering", "repeat_current", False)
        mark_temp = self._cfg_bool("layering", "mark_context_temp", True)
        count_history = self._cfg_bool("layering", "count_history", True)
        count_template = str(
            self._cfg(
                "layering",
                "history_count_template",
                "历史上下文共 {count} 条",
            )
            or "历史上下文共 {count} 条"
        )
        prompt = getattr(req, "prompt", None)
        current = prompt if isinstance(prompt, str) else ""

        parts = getattr(req, "extra_user_content_parts", None)
        if not isinstance(parts, list):
            parts = []
            try:
                req.extra_user_content_parts = parts
            except Exception:
                return

        for part in parts:
            text = self._part_text(part)
            if not text:
                continue
            is_group_context = (
                bool(BEGIN_CONTEXT_RE.search(text))
                or "Belows are group chat context" in text
                or (
                    "<background_context" in text
                    and bool(END_CONTEXT_RE.search(text))
                )
            )
            if not is_group_context:
                continue
            updated = self._drop_duplicate_current_line(text, current)
            if "<background_context>" not in updated and "<background_context " not in updated:
                count = self._count_history(updated, req) if count_history else 0
                attr = f' count="{count}"' if count_history else ""
                prefix = ""
                if count_history and count:
                    prefix = count_template.replace("{count}", str(count)) + "\n"
                updated = (
                    f"<background_context{attr}>\n{prefix}{updated.strip()}\n"
                    "</background_context>"
                )
            if updated != text:
                try:
                    if isinstance(part, dict):
                        part["text"] = updated
                    else:
                        part.text = updated
                except Exception:
                    logger.debug("[context-layers] 包裹 background 失败", exc_info=True)
            if mark_temp:
                self._mark_part_temp(part)

        has_background = any(
            bool(BEGIN_CONTEXT_RE.search(self._part_text(part)))
            or "<background_context" in self._part_text(part)
            for part in parts
        )
        if not has_background:
            return

        if any("<current_message>" in self._part_text(part) for part in parts):
            return
        if not instruction:
            return

        if repeat and current.strip():
            block = (
                f"<current_message>\n{current.strip()}\n</current_message>\n\n"
                f"<instruction>\n{instruction}\n</instruction>"
            )
        else:
            block = f"<instruction>\n{instruction}\n</instruction>"

        if TextPart is None:
            logger.debug("[context-layers] TextPart 不可用，跳过 current 分层")
            return
        try:
            part = TextPart(text=block)
            self._mark_part_temp(part)
            parts.append(part)
            if self._cfg_bool("basic", "debug", False):
                logger.info("[context-layers] 已追加 instruction 分层")
        except Exception:
            logger.debug("[context-layers] 追加 instruction 分层失败", exc_info=True)
