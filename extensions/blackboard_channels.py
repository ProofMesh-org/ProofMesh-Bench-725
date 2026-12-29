"""Optional structured discussion channels. Only the gateway binds token identities."""

from blackboard import CHANNEL_FIELDS, CHANNEL_FIELD_LIMIT, CHANNEL_LIST_LIMIT
from extensions import CHANNEL_LIST, CHANNEL_POST

EXTENSION_MANIFEST = {
    "id": "blackboard-channels",
    "name": "结构化黑板频道",
    "version": "1.0.0",
    "description": "按模板发布与查询进展、质疑和交接消息，不触发复核或晋级。",
}


def _post(args, ctx):
    return ctx.post_channel(**args)


def _list(args, ctx):
    if "channel" in args and not isinstance(args["channel"], str):
        raise ValueError("channel 必须为字符串")
    return ctx.list_channel_posts(**args)


def _template(channel, keys):
    return {
        "properties": {
            "channel": {"const": channel},
            "fields": {
                "type": "object",
                "required": list(keys),
                "additionalProperties": False,
                "properties": {
                    key: {"type": "string", "minLength": 1,
                          "maxLength": 96 if key == "target_id" else CHANNEL_FIELD_LIMIT}
                    for key in keys
                },
            },
        },
    }


_CHANNEL = {"type": "string", "enum": list(CHANNEL_FIELDS)}
TOOLS = [
    {
        "name": CHANNEL_POST,
        "description": "finding 提供主张、证据和置信度或适用范围；critique 指明目标 ID、异议和证据；handoff 说明现状、阻碍和下一步。",
        "inputSchema": {
            "type": "object",
            "required": ["channel", "author_id", "fields"],
            "additionalProperties": False,
            "properties": {"channel": _CHANNEL, "author_id": {"type": "string"}, "fields": {"type": "object"}},
            "oneOf": [_template(name, keys) for name, keys in CHANNEL_FIELDS.items()],
        },
        "handler": _post,
    },
    {
        "name": CHANNEL_LIST,
        "description": "列出最近的频道消息，可按频道筛选。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "channel": _CHANNEL,
                "limit": {"type": "integer", "minimum": 1, "maximum": CHANNEL_LIST_LIMIT, "default": 20},
            },
        },
        "handler": _list,
    },
]
