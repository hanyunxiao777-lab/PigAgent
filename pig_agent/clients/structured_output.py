"""Strict decoding for decision messages. Business tool calls never come from prose."""
import json
import re


def unique(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def decode(message, *, allow_tool=False):
    text = (message.content or "").strip()
    if message.tool_calls:
        if not allow_tool or len(message.tool_calls) != 1 or text:
            raise ValueError("unexpected tool")
        call = message.tool_calls[0].function
        if call.name != "structured_result":
            raise ValueError("unexpected tool")
        text = call.arguments
    text = text.removeprefix("</think>").strip()
    wrapped = re.fullmatch(r"\x60{3}(?:json)?\s*(.*?)\s*\x60{3}", text, re.S | re.I)
    if wrapped:
        text = wrapped[1]
    data = json.loads(text, object_pairs_hook=unique)
    if not isinstance(data, dict):
        raise ValueError("object required")
    return data
