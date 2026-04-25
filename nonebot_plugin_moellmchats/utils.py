import nonebot
import datetime
import ujson as json
import base64
import hashlib
from nonebot.log import logger
from .config import config_parser, config_path
import nonebot_plugin_localstore as store
from random import choice
from pathlib import Path
from os import listdir
from nonebot.adapters.onebot.v11 import MessageSegment, Message
from traceback import format_exc
import re
import inspect
from typing import get_type_hints, get_origin, get_args, Annotated
import aiohttp
try:
    import tomllib
except ImportError:
    import tomli as tomllib

Bot_NICKNAME: str = list(nonebot.get_driver().config.nickname)[0]  # bot的nickname
# 表情包名字缓存
_emotions_cache = None
cache_path = store.get_plugin_cache_dir()
llm_debug_records_path = cache_path / "llm_debug_records.jsonl"
image_cache_path = cache_path / "image_cache"
SUPPORTED_IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif"}


def append_llm_debug_record(
    kind: str,
    request: dict,
    response: dict | None = None,
    meta: dict | None = None,
    error: str | None = None,
):
    """把 LLM 请求与响应写入 JSONL，供后续分析和 mock 使用。"""
    record = {
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "kind": kind,
        "meta": meta or {},
        "request": request,
        "response": response,
        "error": error,
    }
    try:
        llm_debug_records_path.parent.mkdir(parents=True, exist_ok=True)
        with open(llm_debug_records_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        logger.warning(f"写入 LLM 调试记录失败:\n{format_exc()}")


def _detect_image_mime(data: bytes, content_type: str = "") -> str:
    content_type = (content_type or "").split(";")[0].strip().lower()
    if content_type in SUPPORTED_IMAGE_TYPES:
        return content_type
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "image/gif"
    return ""


async def prepare_image_data_urls(image_urls: list[str]) -> tuple[dict[str, dict], list[dict]]:
    """下载并缓存图片，返回原 URL 到 base64 data URL 的映射与错误列表。"""
    prepared = {}
    errors = []
    if not image_urls:
        return prepared, errors

    image_cache_path.mkdir(parents=True, exist_ok=True)
    session = get_session()
    for idx, url in enumerate(image_urls, 1):
        if not url:
            errors.append({"index": idx, "url": url, "error": "empty url"})
            continue

        url_hash = hashlib.sha256(url.encode("utf-8")).hexdigest()
        cache_file = image_cache_path / f"{url_hash}.json"
        if cache_file.exists():
            try:
                with open(cache_file, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                prepared[url] = cached
                continue
            except Exception:
                logger.warning(f"读取图片缓存失败，将重新下载: {cache_file}")

        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=60)) as resp:
                if resp.status != 200:
                    errors.append({"index": idx, "url": url, "error": f"http {resp.status}"})
                    continue
                image_bytes = await resp.read()
                mime = _detect_image_mime(image_bytes, resp.headers.get("Content-Type", ""))
                if mime not in SUPPORTED_IMAGE_TYPES:
                    errors.append(
                        {
                            "index": idx,
                            "url": url,
                            "error": f"unsupported content type: {resp.headers.get('Content-Type', '')}",
                        }
                    )
                    continue

            data_url = f"data:{mime};base64,{base64.b64encode(image_bytes).decode('ascii')}"
            image_hash = hashlib.sha256(image_bytes).hexdigest()
            item = {
                "url": url,
                "data_url": data_url,
                "mime": mime,
                "size": len(image_bytes),
                "hash": image_hash,
                "url_hash": url_hash,
            }
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(item, f, ensure_ascii=False)
            prepared[url] = item
        except Exception as e:
            errors.append({"index": idx, "url": url, "error": str(e)})

    return prepared, errors


# 戳和hello消息
def get_reply_messages(reply_type: str) -> list:
    """获取回复消息，reply_type 可选 'hello' 或 'poke'"""
    reply_file_path = config_path / "replies.toml"
    
    # 如果文件不存在，则自动创建并写入默认文案
    if not reply_file_path.exists():
        default_toml_content = """# 机器人回复文案配置
# 可在文案中使用 {bot_name} 作为机器人昵称的占位符

hello = [
    "你好喵~",
    "呜喵..？！",
    "你好OvO",
    "喵呜 ~ ，叫{bot_name}做什么呢☆",
    "怎么啦qwq",
    "呜喵 ~ ，干嘛喵？",
    "呼喵 ~ 叫可爱的咱有什么事嘛OvO"
]

poke = [
    "嗯？",
    "戳我干嘛qwq",
    "呜喵？",
    "喵！",
    "呜...不要用力戳咱...好疼>_<",
    "请不要戳{bot_name} >_<",
    "放手啦，不给戳QAQ",
    "喵 ~ ！ 戳{bot_name}干嘛喵！",
    "戳坏了，你赔！",
    "呜......戳坏了",
    "呜呜......不要乱戳",
    "喵喵喵？OvO",
    "(。´・ω・)ん?",
    "怎么了喵？",
    "呜喵！......不许戳 (,,• ₃ •,,)",
    "有什么吩咐喵？",
    "啊呜 ~ ",
    "呼喵 ~ 叫可爱的咱有什么事嘛OvO"
]
"""
        try:
            with open(reply_file_path, "w", encoding="utf-8") as f:
                f.write(default_toml_content)
        except Exception as e:
            logger.warning(f"创建 replies.toml 失败: {e}")
            
        # 写入失败或创建默认值后，直接使用兜底字典
        replies_dict = {
            "hello": ["你好喵~", "呜喵..？！", "你好OvO", "喵呜 ~ ，叫{bot_name}做什么呢☆", "怎么啦qwq", "呜喵 ~ ，干嘛喵？", "呼喵 ~ 叫可爱的咱有什么事嘛OvO"],
            "poke": ["嗯？", "戳我干嘛qwq", "呜喵？", "喵！", "呜...不要用力戳咱...好疼>_<", "请不要戳{bot_name} >_<", "放手啦，不给戳QAQ", "喵 ~ ！ 戳{bot_name}干嘛喵！", "戳坏了，你赔！", "呜......戳坏了", "呜呜......不要乱戳", "喵喵喵？OvO", "(。´・ω・)ん?", "怎么了喵？", "呜喵！......不许戳 (,,• ₃ •,,)", "有什么吩咐喵？", "啊呜 ~ ", "呼喵 ~ 叫可爱的咱有什么事嘛OvO"]
        }
    else:
        # 文件存在则读取，tomllib 需要用 "rb" 模式
        try:
            with open(reply_file_path, "rb") as f:
                replies_dict = tomllib.load(f)
        except Exception as e:
            logger.warning(f"读取 replies.toml 失败: {e}")
            replies_dict = {"hello": ["你好喵~"], "poke": ["嗯？"]}  # 兜底回复

    # 获取对应类型的列表
    replies = replies_dict.get(reply_type, ["喵？"])

    # 动态将 {bot_name} 占位符替换为真实的机器人昵称
    return [reply.replace("{bot_name}", Bot_NICKNAME) for reply in replies]


def parse_emotion(text: str) -> tuple:
    """
    解析并剥离文本中的有效表情包，保留非表情包的中括号内容。
    """
    # 1. 获取当前系统真实存在的表情包名称列表
    valid_emotions = get_emotions_names()
    extracted_emotions = []

    # 2. 定义替换回调函数
    def replacer(match):
        name = match.group(1)
        # 校验：如果括号内的名字在图库中存在
        if name in valid_emotions:
            extracted_emotions.append(name)
            return ""  # 确认为表情包，从原文本中剥离（替换为空）

        # 校验失败：说明是普通中括号文本（如 [图片]），原样保留返回
        return match.group(0)

    # 3. 执行正则替换
    pattern = r"\[(.*?)\]"
    replaced_text = re.sub(pattern, replacer, text)

    return replaced_text, extracted_emotions


# 获取表情包名字列表
def get_emotions_names() -> list:
    global _emotions_cache
    if _emotions_cache is None:
        try:
            # 初次调用时读取磁盘并缓存
            _emotions_cache = listdir(config_parser.get_config("emotions_dir"))
        except OSError:
            logger.warning(f"读取表情包目录失败:\n{format_exc()}")
            _emotions_cache = []

    return _emotions_cache


# 获取具体表情包
def get_emotion(emoji_name: str) -> MessageSegment:
    path = Path(config_parser.get_config("emotions_dir")) / emoji_name
    emotion_image_list = list(path.glob("*"))
    if not emotion_image_list:
        return None
    image = path / choice(emotion_image_list)
    try:
        with open(image, "rb") as f:
            img = f.read()
            return MessageSegment.image(img)
    except OSError:
        logger.warning(format_exc())
        return None


# 消息格式转换
async def format_message(event, bot) -> dict:
    text_message = []
    reply_text = ""
    image_urls = []
    mentions = []
    reply_user = None
    sender = event.sender
    current_user = {
        "qq": str(getattr(sender, "user_id", getattr(event, "user_id", ""))),
        "name": getattr(sender, "card", None)
        or getattr(sender, "nickname", None)
        or str(getattr(sender, "user_id", getattr(event, "user_id", ""))),
    }

    # 1. 处理回复消息
    reply_message_id = None
    if reply := getattr(event, "reply", None):
        reply_message_id = str(getattr(reply, "message_id", "") or "")
        reply_segments = []
        for seg in event.reply.message:
            if seg.type == "text":
                reply_segments.append(seg.data.get("text", ""))
            elif seg.type == "image":
                reply_segments.append("[图片]")
            elif seg.type == "at":
                reply_segments.append("[提及]")
        reply_text = "".join(reply_segments).strip()
        reply_user = {
            "qq": str(getattr(reply.sender, "user_id", "")),
            "name": reply.sender.card or reply.sender.nickname,
        }

        try:
            quoted_message = await bot.get_msg(message_id=reply.message_id)
            message_list = quoted_message["message"]
            if isinstance(message_list, str):
                message_image = Message(message_list)
                for seg in message_image:
                    if seg.type == "image":
                        if url := seg.data.get("url"):
                            image_urls.append(url)
            else:
                for message in message_list:
                    if message.get("type") == "image":
                        if url := message.get("data", {}).get("url"):
                            image_urls.append(url)
        except Exception:
            logger.warning("获取回复消息图片失败")

    # 2. 处理当前消息
    segments = []
    for msgseg in event.get_message():
        if msgseg.type == "at":
            qq = str(msgseg.data.get("qq"))
            if qq != str(nonebot.get_bot().self_id):
                name = await get_member_name(event.group_id, qq, bot)
                mentions.append({"qq": qq, "name": name})
                text_message.append(name)
                segments.append({"type": "at", "qq": qq, "name": name})
        elif msgseg.type == "image":
            text_message.append("[图片]")
            if url := msgseg.data.get("url"):
                image_urls.append(url)
                segments.append({"type": "image", "url": url})
            else:
                segments.append({"type": "image"})
        elif msgseg.type == "face":
            pass
        elif msgseg.type == "text":
            if plain := msgseg.data.get("text", ""):
                if plain.startswith("ai"):
                    text_message.append(plain[2:])
                    segments.append({"type": "text", "text": plain[2:]})
                else:
                    text_message.append(plain)
                    segments.append({"type": "text", "text": plain})

    sender_qq = str(getattr(sender, "user_id", getattr(event, "user_id", "")))
    sender_name = (
        getattr(sender, "card", None)
        or getattr(sender, "nickname", None)
        or sender_qq
    )
    message_id = str(getattr(event, "message_id", "") or "")
    timestamp = int(getattr(event, "time", 0) or 0)
    message_types = sorted({seg.get("type", "unknown") for seg in segments}) or ["unknown"]
    message_type = message_types[0] if len(message_types) == 1 else "mixed"
    structured_record = {
        "message_id": message_id,
        "timestamp": timestamp,
        "sender_qq": sender_qq,
        "sender_id": sender_qq,
        "sender_name": sender_name,
        "message_type": message_type,
        "segments": segments,
        "message_types": message_types,
        "reply_message_id": reply_message_id,
        "reply_text": reply_text,
        "reply_user": reply_user,
        "mentions": mentions,
    }

    return {
        "text": text_message,
        "reply": reply_text,
        "images": image_urls,
        "mentions": mentions,
        "reply_user": reply_user,
        "current_user": current_user,
        "message_id": message_id,
        "timestamp": timestamp,
        "sender_qq": sender_qq,
        "sender_id": sender_qq,
        "message_type": message_type,
        "reply_message_id": reply_message_id,
        "message_types": message_types,
        "structured_record": structured_record,
    }


def render_structured_message_to_plain(record: dict, mode: str = "group_context") -> str:
    """将结构化消息记录渲染为纯文本，供 LLM 上下文使用。"""
    if not record:
        return ""

    timestamp = int(record.get("timestamp") or 0)
    if timestamp > 0:
        ts = datetime.datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")
    else:
        ts = "未知时间"
    prefix = f"[{ts}]"

    sender_name = record.get("sender_name") or record.get("sender_qq") or "未知用户"
    sender_qq = record.get("sender_qq") or record.get("sender_id") or "unknown"
    segments = record.get("segments") or []
    parts = []
    for seg in segments:
        seg_type = seg.get("type")
        if seg_type == "text":
            text = seg.get("text", "")
            if text:
                parts.append(text)
        elif seg_type == "image":
            parts.append("[图片]")
        elif seg_type == "at":
            parts.append(f"@{seg.get('name') or seg.get('qq') or '提及对象'}")
        else:
            parts.append(f"[{seg_type or '未知类型'}]")

    body = "".join(parts).strip()
    reply_text = (record.get("reply_text") or "").strip()
    reply_user = record.get("reply_user") or {}
    if reply_text:
        reply_name = reply_user.get("name") or reply_user.get("qq") or "被引用者"
        body = f"[引用消息: {reply_name}说「{reply_text}」] {body}".strip()

    header = f"{prefix}[{sender_name}][{sender_qq}]:"
    return f"{header}\n{body}".strip()


async def get_member_name(group: int, sender_id: int, bot) -> str:  # 将QQ号转换成昵称
    try:
        member_info = await bot.get_group_member_info(
            group_id=group, user_id=sender_id, no_cache=False
        )
        name = member_info.get("card") or member_info.get("nickname")
    except Exception:
        name = sender_id
        logger.warning("获取成员info失败")
    return str(name)


def build_schema_from_func(func) -> dict:
    """
    动态解析异步函数，自动生成 LLM 工具所需的 Schema 字典。
    通过 typing.Annotated 提取参数描述，通过 docstring 提取工具描述。
    """
    tool_name = func.__name__
    # 直接使用整段 docstring 作为工具描述，无需正则解析
    tool_desc = inspect.getdoc(func) or "未提供功能描述"

    sig = inspect.signature(func)
    try:
        # 必须加 include_extras=True 才能保留 Annotated 里的元数据
        type_hints = get_type_hints(func, include_extras=True)
    except Exception:
        type_hints = {}

    properties = {}
    required = []

    # Python 类型映射到 JSON Schema 类型
    type_map = {
        str: "string",
        int: "integer",
        float: "number",
        bool: "boolean",
        list: "array",
        dict: "object",
    }

    for param_name, param in sig.parameters.items():
        if param_name in ("self", "cls") or param_name.startswith("_"):
            continue

        hint = type_hints.get(param_name, str)
        param_desc = f"参数 {param_name}"
        param_type = str

        # 解析 Annotated[Type, "描述"]
        if get_origin(hint) is Annotated:
            args = get_args(hint)
            param_type = args[0]  # 真实类型 (如 str)
            # 遍历元数据，寻找字符串作为描述
            for metadata in args[1:]:
                if isinstance(metadata, str):
                    param_desc = metadata
                    break
        else:
            param_type = hint

        # 映射类型，若不在 type_map 中则默认 fallback 到 "string"
        json_type = type_map.get(param_type, "string")

        properties[param_name] = {"type": json_type, "description": param_desc}

        # 没有默认值即为必填参数
        if param.default == inspect.Parameter.empty:
            required.append(param_name)

    return {
        "name": tool_name,
        "description": tool_desc,
        "parameters": {
            "type": "object",
            "properties": properties,
            "required": required,
        },
        "func": func,
    }


# ── 全局 aiohttp session ──────────────────────────────────────────────────────

_session: aiohttp.ClientSession | None = None


def get_session() -> aiohttp.ClientSession:
    if _session is None or _session.closed:
        raise RuntimeError("HTTP session not initialized")
    return _session


async def init_session() -> None:
    global _session
    _session = aiohttp.ClientSession()


async def close_session() -> None:
    global _session
    if _session and not _session.closed:
        await _session.close()
        _session = None
