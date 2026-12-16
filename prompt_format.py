import datetime as dt
import json
import math
import os
import re

import jinja2
from jinja2.ext import loopcontrols
from jinja2.sandbox import ImmutableSandboxedEnvironment

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = json.load(open(os.path.join(HERE, "tools.json"), encoding="utf-8"))


GROUP_TOOLS = {t["function"]["name"] for t in TOOLS if t["function"]["name"].startswith("group_")}
STUDENT_TOOLS = [t for t in TOOLS if t["function"]["name"] not in GROUP_TOOLS]
STAROSTA_MARK = "; староста группы."
TEMPLATE = open(os.path.join(HERE, "chat_template.jinja"), encoding="utf-8").read()


def _tojson(x, ensure_ascii=False, indent=None, separators=None, sort_keys=False):

    return json.dumps(
        x, ensure_ascii=ensure_ascii, indent=indent, separators=separators, sort_keys=sort_keys
    )


def _raise(message):
    raise jinja2.exceptions.TemplateError(message)


_env = ImmutableSandboxedEnvironment(
    trim_blocks=True, lstrip_blocks=True, extensions=[loopcontrols]
)
_env.filters["tojson"] = _tojson
_env.globals["raise_exception"] = _raise
_env.globals["strftime_now"] = lambda fmt: dt.datetime.now().strftime(fmt)
_compiled = {}


CALL_THRESHOLD = 0.5


def _compile(template):
    text = TEMPLATE if template is None else template
    if text not in _compiled:
        _compiled[text] = _env.from_string(text)
    return _compiled[text]


def tools_for(messages):

    first = messages[0] if messages else {}
    starosta = first.get("role") == "system" and (first.get("content") or "").endswith(
        STAROSTA_MARK
    )
    return TOOLS if starosta else STUDENT_TOOLS


def render(messages, tools=None, add_generation_prompt=False, template=None):

    tools = tools_for(messages) if tools is None else tools
    return _compile(template).render(
        messages=messages, tools=tools, documents=None, add_generation_prompt=add_generation_prompt
    )


def answer_prefix(template=None):

    mark = "ОТВЕТ_7f3a"
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]
    head = render(msgs, add_generation_prompt=True, template=template)
    full = render(msgs + [{"role": "assistant", "content": mark}], template=template)
    if not full.startswith(head) or mark not in full:
        return ""
    return full[len(head) : full.index(mark)]


def prompt_diff(other, dialogs, tools=None, template=None, gen_only=False):

    if isinstance(other, str):
        t = _compile(other)
        other = lambda m, gen: t.render(
            messages=m,
            tools=tools_for(m) if tools is None else tools,
            documents=None,
            add_generation_prompt=gen,
        )
    for m in dialogs:
        parts = [(m[:k], True) for k, x in enumerate(m) if x["role"] == "assistant"]
        for part, gen in parts if gen_only else [(m, False)] + parts:
            mine, theirs = render(part, tools, gen, template), other(part, gen)
            if mine != theirs:
                return mine, theirs
    return None


def first_token_probs(resp):

    cp = resp.get("completion_probabilities") or []
    if not cp:
        return None
    out = [
        (x.get("id"), x.get("token") or "", math.exp(x["logprob"]))
        for x in cp[0].get("top_logprobs") or []
    ]
    out += [
        (x.get("id"), x.get("token") or x.get("tok_str") or "", x["prob"])
        for x in cp[0].get("top_probs") or cp[0].get("probs") or []
    ]
    return sorted(out, key=lambda x: -x[2])


def tool_call_prob(probs, tool_call_id=151657):

    return sum(p for i, t, p in probs if i == tool_call_id or t == "<tool_call>")


def call_msg(calls):

    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"type": "function", "function": {"name": name, "arguments": args}}
            for name, args in calls
        ],
    }


def tool_msg(name, result):

    return {
        "role": "tool",
        "name": name,
        "content": json.dumps(result, ensure_ascii=False, default=str),
    }


_CHECK = [
    {"role": "system", "content": "s"},
    {"role": "user", "content": "что завтра?"},
    call_msg([("get_schedule", {"day": "tomorrow"})]),
    tool_msg("get_schedule", {"pairs": []}),
    {"role": "assistant", "content": "Завтра пар нет."},
    {"role": "user", "content": "спасибо"},
    {"role": "assistant", "content": "Обращайся!"},
]


def pick_template(tpl):

    if not tpl:
        return None, answer_prefix(), "сервер не отдал шаблон чата"
    try:
        if prompt_diff(tpl, [_CHECK], gen_only=True):
            return (
                None,
                answer_prefix(),
                "шаблон чата из .gguf собирает промпт не так, как при обучении",
            )
        return tpl, answer_prefix(tpl), None
    except Exception as e:
        return (
            None,
            answer_prefix(),
            f"шаблон чата из .gguf не собирается ({type(e).__name__}: {e})",
        )


_CALL = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S)
BROKEN = ("<битый вызов>", "<битый JSON>")


def parse_calls(text):

    calls = []
    for m in _CALL.finditer(text):
        try:
            calls.append(json.loads(m.group(1)))
        except json.JSONDecodeError:
            calls.append({"name": BROKEN[1], "arguments": {}})
    if not calls and "<tool_call>" in text:
        calls.append({"name": BROKEN[0], "arguments": {}})
    return calls


def parse_call(text):

    calls = parse_calls(text)
    return calls[0] if calls else None


def answer_text(text):

    text = text.split("<tool_call>")[0]
    if "</think>" in text:
        text = text.split("</think>")[-1]
    return text.replace("<|im_end|>", "").strip()
