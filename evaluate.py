import argparse
import collections
import json
import re
import sys

from unsloth import FastLanguageModel

from prompt_format import (
    CALL_THRESHOLD,
    answer_prefix,
    answer_text,
    parse_call,
    prompt_diff,
    tools_for,
)
from conversation import _nums, _stems
from campus import resolve_building, resolve_subject

ap = argparse.ArgumentParser()
ap.add_argument("--model", default="out/lora")
ap.add_argument("--data", default="data/eval.jsonl")
ap.add_argument("--limit", type=int, default=0, help="сколько примеров (0 — все)")
ap.add_argument("--max-errors", type=int, default=20, help="сколько ошибок показать (-1 — все)")
ap.add_argument(
    "--step",
    type=int,
    choices=(1, 2, 3),
    default=1,
    help="1 — первый ответ на вопрос; 2 — ответ после результата инструмента; "
    "3 — ответ на следующие сообщения студента (выбрал номер, сказал «да», уточнил время)",
)
ap.add_argument(
    "--show-text",
    type=int,
    default=0,
    help="сколько ответов текстом напечатать (посмотреть, как Ишка болтает)",
)
a = ap.parse_args()

model, tok = FastLanguageModel.from_pretrained(a.model, max_seq_length=4096, load_in_4bit=True)
FastLanguageModel.for_inference(model)
model.generation_config.max_length = None
TPL = tok.chat_template if isinstance(tok.chat_template, str) else None
PREFIX = answer_prefix(TPL)
TOOL_CALL = tok.convert_tokens_to_ids("<tool_call>")
print(
    "Шаблон чата модели: ответ текстом "
    + (
        f"начинается с {PREFIX!r} (официальный шаблон Qwen3-2507: так модель"
        " видела ответы при обучении)"
        if PREFIX
        else "начинается сразу с текста"
    )
)

_diff = prompt_diff(
    lambda m, gen: tok.apply_chat_template(
        m, tools=tools_for(m), tokenize=False, add_generation_prompt=gen
    ),
    [json.loads(l)["messages"] for l in list(open(a.data, encoding="utf-8"))[:5]],
    template=TPL,
)
if _diff:
    print(
        "⚠️ prompt_format.py собирает шаблон модели не так, как transformers: chat.py будет подавать модели"
        " другой формат. Пришли это сообщение."
    )


MAX_NEW = 1024 if a.show_text else 256


def _generate(prompt, **kw):
    ids = tok(prompt, return_tensors="pt").to(model.device)
    out = model.generate(
        **ids,
        max_new_tokens=MAX_NEW,
        do_sample=False,
        temperature=None,
        top_p=None,
        top_k=None,
        return_dict_in_generate=True,
        **kw,
    )
    seq = out.sequences if hasattr(out, "sequences") else out
    text = tok.decode(seq[0][ids["input_ids"].shape[1] :], skip_special_tokens=False)
    return text, getattr(out, "scores", None)


def generate(msgs):

    prompt = tok.apply_chat_template(
        msgs, tools=tools_for(msgs), tokenize=False, add_generation_prompt=True
    )
    greedy, scores = _generate(prompt, output_scores=True)
    p = scores[0][0].float().softmax(-1)[TOOL_CALL].item() if scores else None
    if p is None or p >= CALL_THRESHOLD or parse_call(greedy) is None:
        return greedy, greedy, p

    return _generate(prompt + PREFIX, suppress_tokens=[TOOL_CALL])[0], greedy, p


def pct(p):
    return "?" if p is None else f"{p:.0%}"


def raw(text, n=150):
    text = text.split("<|im_end|>")[0].replace("\n", "⏎ ")
    return repr(text if len(text) <= n else text[:n] + "…")


norm = lambda v: str(v).lower().strip()
FREE = {"text", "task", "title"}
words = lambda v: re.sub(r"[^\w]+", " ", norm(v).replace("ё", "е")).strip()


def clean(args):

    return {
        k: v
        for k, v in args.items()
        if not (v is None or v == "" or v == [] or (k == "all" and v is False))
    }


def same_args(ga, pa):
    ga, pa = clean(ga), clean(pa)
    if set(ga) != set(pa):
        return False
    for k, v in ga.items():
        if k in FREE:
            g, p = words(v), words(pa[k])
            if not (g == p or (g and p and (g in p or p in g))):
                return False
        elif k == "query":
            g, p = set(_stems(str(v))), set(_stems(str(pa[k])))
            if not (g == p or (g and p and (g <= p or p <= g))):
                return False
        elif k == "subject":
            if norm(v) != norm(pa[k]) and (
                resolve_subject(v) is None or resolve_subject(v) != resolve_subject(pa[k])
            ):
                return False
        elif k in ("building", "from_building"):
            if norm(v) != norm(pa[k]) and (
                resolve_building(v) is None or resolve_building(v) != resolve_building(pa[k])
            ):
                return False
        elif k == "numbers":
            if _nums(pa[k]) is None or sorted(_nums(v) or []) != sorted(_nums(pa[k])):
                return False
        elif norm(v) != norm(pa[k]):
            return False
    return True


n = name_ok = args_ok = g_name_ok = 0
per, hit = collections.Counter(), collections.Counter()
errors = []


def error(text):
    errors.append(text)
    if a.max_errors < 0 or len(errors) <= a.max_errors:
        print(text, flush=True)


lines = list(open(a.data, encoding="utf-8"))
lines = lines[: a.limit or len(lines)]


REFUSAL = re.compile(
    r"больше по уч[её]б|я не помощник|темы я не объясняю|объяснять темы я не умею|это не ко мне|"
    r"не моя тема|не по адресу",
    re.I,
)
refusals = [0, 0]
shown = 0


def check_text(q, gold, text):

    global shown
    t = answer_text(text)
    if shown < a.show_text:
        shown += 1
        print(f"[ответ] {q!r}\n  {t[:1500]}\n", flush=True)
    if REFUSAL.search(gold.get("content") or ""):
        return False
    refusals[1] += 1
    if REFUSAL.search(t):
        refusals[0] += 1
        error(
            f"[отказ] {q!r}: в датасете ответ по существу, а Ишка отказал\n  ответ: {raw(text, 300)}"
        )
        return True
    return False


def print_refusals():
    if refusals[1]:
        print(f"Отказал там, где ждали ответ по существу: {refusals[0]}/{refusals[1]}")


def step2():

    n = ok = texts = texts_ok = g_ok = 0
    per, hit, extra = collections.Counter(), collections.Counter(), collections.Counter()
    for i, line in enumerate(lines, 1):
        msgs = json.loads(line)["messages"]
        for j, m in enumerate(msgs[:-1]):
            if m["role"] != "tool" or msgs[j + 1]["role"] != "assistant":
                continue
            gold = msgs[j + 1]
            text, greedy, p = generate(msgs[: j + 1])
            call, gcall = parse_call(text), parse_call(greedy)
            q = [x["content"] for x in msgs[:j] if x["role"] == "user"][-1]
            key = m.get("name") or msgs[j - 1]["tool_calls"][0]["function"]["name"]
            n += 1
            per[key] += 1
            if gold.get("tool_calls"):
                want = gold["tool_calls"][0]["function"]["name"]
                good = bool(call) and call.get("name") == want
                g_ok += bool(gcall) and gcall.get("name") == want
                if not good:
                    error(
                        f"[шаг 2, инструмент] {q!r} после {key}: ждали {want}, получили {call and call.get('name')}"
                        f" (P(<tool_call>) = {pct(p)})\n  сырой ответ: {raw(text)}"
                    )
            else:
                texts += 1
                good = call is None and bool(answer_text(text))
                texts_ok += good
                g_ok += gcall is None and bool(answer_text(greedy))
                if call:
                    extra[call.get("name")] += 1
                    error(
                        f"[шаг 2, лишний вызов] {q!r} после {key}: ждали ответ текстом, получили {call.get('name')} "
                        f"{call.get('arguments')} (P(<tool_call>) = {pct(p)})\n  сырой ответ: {raw(text)}"
                    )
                elif not good:
                    error(f"[шаг 2, пустой ответ] {q!r} после {key}\n  сырой ответ: {raw(text)}")
            ok += good
            hit[key] += good
        if i % 10 == 0 or i == len(lines):
            print(f"  проверено диалогов {i}/{len(lines)}", file=sys.stderr, flush=True)

    if 0 <= a.max_errors < len(errors):
        print(
            f"... не показано ошибок: {len(errors) - a.max_errors} (показать все: --max-errors -1)"
        )
    if not n:
        raise SystemExit("В данных нет результатов инструментов")
    print(
        f"\nШагов после результата инструмента: {n}\nВерно: {ok / n:.0%} (жадным выбором токена, как раньше: {g_ok / n:.0%})"
    )
    if texts:
        print(f"Ответил текстом, где ждали текст: {texts_ok}/{texts} ({texts_ok / texts:.0%})")
    if n > texts:
        print(f"Сделал нужный следующий вызов: {ok - texts_ok}/{n - texts}")
    if extra:
        print("Лишние вызовы вместо ответа:", ", ".join(f"{k} {v}" for k, v in extra.most_common()))
    print("\nПо инструментам (чей результат перед ответом; верно/всего):")
    for k, v in per.most_common():
        print(f"  {k}: {hit[k]}/{v}")


def step3():

    n = ok = g_ok = 0
    per, hit = collections.Counter(), collections.Counter()
    for i, line in enumerate(lines, 1):
        msgs = json.loads(line)["messages"]
        for j in [j for j, m in enumerate(msgs) if m["role"] == "user"][1:]:
            gold = msgs[j + 1]
            text, greedy, p = generate(msgs[: j + 1])
            call, gcall = parse_call(text), parse_call(greedy)
            n += 1
            if gold.get("tool_calls"):
                g = gold["tool_calls"][0]["function"]
                key, pa = g["name"], (call or {}).get("arguments") or {}
                if isinstance(pa, str):
                    try:
                        pa = json.loads(pa)
                    except ValueError:
                        pass
                good = (
                    bool(call)
                    and call.get("name") == g["name"]
                    and isinstance(pa, dict)
                    and same_args(g["arguments"], pa)
                )
                g_ok += bool(gcall) and gcall.get("name") == g["name"]
                if not good:
                    error(
                        f"[шаг 3] {msgs[j]['content']!r}: ждали {g['name']} {g['arguments']}, получили "
                        f"{call and call.get('name')} {pa if call else ''} (P(<tool_call>) = {pct(p)})\n  сырой ответ: {raw(text)}"
                    )
            else:
                key = "ответ текстом"
                good = (
                    call is None
                    and bool(answer_text(text))
                    and not check_text(msgs[j]["content"], gold, text)
                )
                g_ok += gcall is None
                if call is not None or not answer_text(text):
                    error(
                        f"[шаг 3, ждали текст] {msgs[j]['content']!r}: получили {call and call.get('name')} "
                        f"(P(<tool_call>) = {pct(p)})\n  сырой ответ: {raw(text)}"
                    )
            ok += good
            per[key] += 1
            hit[key] += good
        if i % 10 == 0 or i == len(lines):
            print(f"  проверено диалогов {i}/{len(lines)}", file=sys.stderr, flush=True)

    if 0 <= a.max_errors < len(errors):
        print(
            f"... не показано ошибок: {len(errors) - a.max_errors} (показать все: --max-errors -1)"
        )
    if not n:
        raise SystemExit("В данных нет диалогов с несколькими сообщениями студента")
    print(
        f"\nСледующих сообщений студента: {n}\nВерно (инструмент и аргументы или ответ текстом): {ok / n:.0%}"
        f" (жадным выбором токена, только инструмент: {g_ok / n:.0%})"
    )
    print_refusals()
    print("\nПо инструментам (верно/всего):")
    for k, v in per.most_common():
        print(f"  {k}: {hit[k]}/{v}")


if a.step == 2:
    step2()
    raise SystemExit
if a.step == 3:
    step3()
    raise SystemExit

for line in lines:
    msgs = json.loads(line)["messages"]
    gold = msgs[2]
    text, greedy, p = generate(msgs[:2])
    call, gcall = parse_call(text), parse_call(greedy)
    n += 1
    if gold.get("tool_calls"):
        key = gold["tool_calls"][0]["function"]["name"]
    else:
        key = (
            "без инструмента"
            if not any(m.get("tool_calls") for m in msgs[3:])
            else "болтовня, потом инструмент"
            if "eval_chat" in a.data
            else "объяснение, потом инструмент"
            if len(gold["content"]) >= 300
            else "уточняющий вопрос"
        )
    per[key] += 1
    before = args_ok
    if gold.get("tool_calls"):
        g = gold["tool_calls"][0]["function"]
        g_name_ok += bool(gcall) and gcall.get("name") == g["name"]
        if call and call.get("name") == g["name"]:
            name_ok += 1
            ga, pa = g["arguments"], call.get("arguments") or {}
            if isinstance(pa, str):
                try:
                    pa = json.loads(pa)
                except ValueError:
                    pass
            if isinstance(pa, dict) and same_args(ga, pa):
                args_ok += 1
            else:
                error(f"[аргументы] {msgs[1]['content']!r}\n  ждали {ga}\n  получили {pa}")
        else:
            error(
                f"[инструмент] {msgs[1]['content']!r}: ждали {g['name']}, получили {call and call.get('name')}"
                f" (P(<tool_call>) = {pct(p)})\n  сырой ответ: {raw(text)}"
            )
    else:
        refused = call is None and check_text(msgs[1]["content"], gold, text)
        name_ok += call is None
        args_ok += call is None and not refused
        g_name_ok += gcall is None
        if call:
            error(
                f"[лишний вызов] {msgs[1]['content']!r}: ждали ответ текстом, получили {call.get('name')}"
                f" (P(<tool_call>) = {pct(p)})\n  сырой ответ: {raw(text)}"
            )
    hit[key] += args_ok - before
    if n % 10 == 0 or n == len(lines):
        print(f"  проверено {n}/{len(lines)}", file=sys.stderr, flush=True)

if 0 <= a.max_errors < len(errors):
    print(f"... не показано ошибок: {len(errors) - a.max_errors} (показать все: --max-errors -1)")

print(
    f"\nПримеров: {n}\nИнструмент выбран верно: {name_ok / n:.0%} (жадным выбором токена, как раньше: {g_name_ok / n:.0%})"
    f"\nИнструмент и аргументы верно: {args_ok / n:.0%} (ответ-отказ там, где ждали ответ по существу, — не верно)"
)
print_refusals()
print("\nПо инструментам (инструмент и аргументы верно):")
for k, v in per.most_common():
    print(f"  {k}: {hit[k]}/{v}")
