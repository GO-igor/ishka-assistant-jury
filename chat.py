import argparse
import datetime as dt
import getpass
import json
import os
import select
import sys
import unicodedata
import urllib.error
import urllib.request

from backend import Backend
from dates import with_words
from conversation import Conversation
from gen_dataset import system
from guard import Guard
from records import reminder_line
from prompt_format import (
    TOOLS,
    tools_for,
    BROKEN,
    CALL_THRESHOLD,
    render,
    answer_prefix,
    parse_calls,
    answer_text,
    call_msg,
    tool_msg,
    first_token_probs,
    tool_call_prob,
    pick_template,
)
from store import DEFAULT_DB, GUEST_NOTICE, Store, guest

ap = argparse.ArgumentParser()
ap.add_argument(
    "--url", default="http://localhost:8080", help="адрес сервера (для --api openai — с /v1)"
)
ap.add_argument(
    "--api",
    choices=("completion", "openai"),
    default="completion",
    help="completion — llama-server, промпт как при обучении; openai — Ollama, vLLM и т. п.",
)
ap.add_argument("--name", default="ishka", help="имя модели (только для --api openai)")
ap.add_argument(
    "--now",
    help="подменить текущее время: '2026-10-06 12:10' (база тогда не меняется: прошедшее не удаляется)",
)
ap.add_argument(
    "--login", help="логин (пароль спросит); без него спросит и логин, пустой — без входа"
)
ap.add_argument(
    "--guest", action="store_true", help="без входа: Ишка не знает группу и преподавателей"
)
ap.add_argument("--db", help="база аккаунтов (по умолчанию db/ishka.sqlite)")
ap.add_argument("--debug", action="store_true", help="печатать сырой ответ модели")
a = ap.parse_args()

now = (
    dt.datetime.fromisoformat(a.now)
    if a.now
    else dt.datetime.now().replace(second=0, microsecond=0)
)
guard = Guard()
if guard.error:
    raise SystemExit(
        f"Не читается список запретных фраз {guard.error.split(';')[0]}. Исправь файл и запусти снова."
    )
path = a.db or os.environ.get("ISHKA_DB") or str(DEFAULT_DB)
hint = f"  python accounts.py{f' --db {a.db}' if a.db else ''} add {a.login or 'ivanov'} --group 8К51 --subgroup 2 --english Аксёнова"
login = "" if a.guest else a.login
if login is None:
    try:
        login = input("логин (Enter — без входа): ").strip() if os.path.exists(path) else ""
    except EOFError:
        login = ""
if login:
    if not os.path.exists(path):
        raise SystemExit(f"Базы аккаунтов {path} нет: сначала заведи аккаунт, например\n{hint}")
    store = Store(path)
    password = os.environ.get("ISHKA_PASSWORD")
    if password is None:
        password = getpass.getpass("пароль: ")
    acc = store.check_login(unicodedata.normalize("NFC", login), password)
    if not acc:
        raise SystemExit("Неверный логин или пароль")
    if not a.now:
        store.purge_posts(now.strftime("%Y-%m-%d %H:%M"))
    print(
        f"Привет, {acc['name'] or acc['login']}! Группа {acc['grp']}"
        + (
            ", ты староста: можешь отправлять группе объявления и Д/З."
            if acc["role"] == "starosta"
            else "."
        )
    )
else:
    store, acc = guest()
    print(GUEST_NOTICE)
    print(
        "Войти: python chat.py --login <логин>"
        + ("" if os.path.exists(path) else f" (аккаунт заводится так:\n{hint})")
    )
conv = Conversation()
backend = Backend(now, store.profile(acc), store, acc["id"], conv)
NAMES = {t["function"]["name"] for t in TOOLS}
msgs = [system(now, backend.profile)]
MAX_ROUNDS = 4
KEEP_TURNS = 8
N_PREDICT = 1024
FALLBACK = "Не получилось ответить 😅 Попробуй сформулировать иначе."


class ContextOverflow(Exception):
    pass


class Blocked(Exception):
    def __init__(self, hit):
        super().__init__(hit["phrase"])
        self.hit = hit


class ServerError(Exception):
    pass


BASE = a.url.rstrip("/")
if a.api == "completion" and BASE.endswith("/v1"):
    BASE = BASE[:-3]
_http = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post(path, body=None):

    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data, {"Content-Type": "application/json"})
    try:
        with _http.open(req, timeout=900) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            err = json.loads(raw).get("error") or {}
        except ValueError:
            err = {}
        err = err if isinstance(err, dict) else {"message": str(err)}
        msg = err.get("message") or raw[:300] or e.reason
        if err.get("type") == "exceed_context_size_error" or "context size" in msg:
            raise ContextOverflow(msg)
        if e.code == 404:
            msg = f"{BASE}{path} не найден — это не llama-server? Для Ollama/vLLM запусти с --api openai"
        raise ServerError(f"HTTP {e.code}: {msg}")
    except (urllib.error.URLError, OSError) as e:
        raise ServerError(
            f"сервер {BASE} не отвечает ({getattr(e, 'reason', e)}): запущен ли llama-server в окне 1?"
        )


def special_id(text, default):

    try:
        ids = post("/tokenize", {"content": text, "add_special": False, "parse_special": True}).get(
            "tokens", []
        )
        return ids[0] if len(ids) == 1 and isinstance(ids[0], int) else default
    except ServerError as e:
        print(f"  [{e}]")
        return default


def model_template():

    try:
        tpl = post("/props").get("chat_template")
    except ServerError:
        return None, answer_prefix(), False
    tpl, prefix, why = pick_template(tpl)
    if why:
        print(f"  [{why}: беру chat_template.jinja]")
    if a.debug:
        print(
            f"  [шаблон: {'из .gguf' if tpl else 'chat_template.jinja'}, начало ответа {prefix!r}]"
        )
    return tpl, prefix, True


def generate_completion(force_text):
    global MODEL_TEMPLATE, ANSWER_PREFIX, TEMPLATE_READY
    if not TEMPLATE_READY:
        MODEL_TEMPLATE, ANSWER_PREFIX, TEMPLATE_READY = model_template()
    prompt = render(msgs, add_generation_prompt=True, template=MODEL_TEMPLATE)
    if not force_text:
        probs = first_token_probs(
            post(
                "/completion",
                {
                    "prompt": prompt,
                    "n_predict": 1,
                    "temperature": 0,
                    "n_probs": 10,
                    "cache_prompt": True,
                },
            )
        )
        if probs is not None:
            p = tool_call_prob(probs, TOOL_CALL_ID)
            if a.debug:
                print(f"  [P(<tool_call>) = {p:.0%}]")
            force_text = p < CALL_THRESHOLD
    body = {
        "prompt": prompt,
        "n_predict": N_PREDICT,
        "temperature": 0,
        "stop": ["<|im_end|>"],
        "cache_prompt": True,
    }
    if force_text:
        body["prompt"] = prompt + ANSWER_PREFIX
        body["logit_bias"] = [[TOOL_CALL_ID, False]]
    r = post("/completion", body)
    text = r.get("content") or ""
    if r.get("stop_type") == "limit":
        print(
            f"  [ответ обрезан: длиннее {N_PREDICT} токенов]"
            if (r.get("tokens_predicted") or 0) >= N_PREDICT
            else "  [ответ обрезан: кончился контекст сервера, запусти llama-server с -c 16384]"
        )
    return text, parse_calls(text)


def to_openai(history):

    out, ids = [], []
    for i, m in enumerate(history):
        m = dict(m)
        if m.get("tool_calls"):
            ids = [f"call_{i}_{j}" for j in range(len(m["tool_calls"]))]
            m["tool_calls"] = [
                {
                    "id": k,
                    "type": "function",
                    "function": {
                        "name": c["function"]["name"],
                        "arguments": json.dumps(c["function"]["arguments"], ensure_ascii=False),
                    },
                }
                for k, c in zip(ids, m["tool_calls"])
            ]
        elif m["role"] == "tool":
            m["tool_call_id"] = ids.pop(0) if ids else "call"
            m.pop("name", None)
        out.append(m)
    return out


def generate_openai(force_text):
    kw = dict(
        model=a.name,
        messages=to_openai(msgs),
        tools=tools_for(msgs),
        temperature=0,
        tool_choice="none" if force_text else "auto",
    )
    try:
        m = client.chat.completions.create(**kw).choices[0].message
    except openai.BadRequestError as e:
        if "context" in str(e):
            raise ContextOverflow(str(e))
        raise ServerError(str(e))
    except openai.APIStatusError as e:
        raise ServerError(f"HTTP {e.status_code}: {e.message}")
    except openai.APIConnectionError as e:
        raise ServerError(f"сервер {a.url} не отвечает ({e})")
    text = m.content or ""
    calls = [
        {"name": c.function.name, "arguments": c.function.arguments} for c in m.tool_calls or []
    ]
    return text, calls or parse_calls(text)


if a.api == "openai":
    import openai

    client = openai.OpenAI(base_url=BASE if BASE.endswith("/v1") else BASE + "/v1", api_key="local")
    generate = generate_openai
else:
    generate = generate_completion
    TOOL_CALL_ID = special_id("<tool_call>", 151657)
    MODEL_TEMPLATE, ANSWER_PREFIX, TEMPLATE_READY = model_template()


def forget_old(keep):

    users = [i for i, x in enumerate(msgs) if x["role"] == "user"]
    if len(users) > keep:
        del msgs[1 : users[-keep]]


last_raw = [""]


def ask(force_text):
    try:
        text, calls = generate(force_text)
    except ContextOverflow:
        forget_old(1)
        print("  [начало диалога забыто: не хватило контекста сервера]")
        text, calls = generate(force_text)
    last_raw[0] = text
    if a.debug:
        print(
            f"  [модель: {text!r}]"
            if not guard.check(text or "")
            else "  [модель: скрыто, в ответе запретная фраза]"
        )
    return text, calls


def norm_args(args):
    try:
        while isinstance(args, str):
            args = json.loads(args or "{}")
    except ValueError:
        pass
    return {} if args is None else args


schedule_notices = []


def run_tools(calls):

    results = []
    for name, args in calls:
        try:
            if name not in NAMES:
                raise ValueError(f"нет такого инструмента: {name}")
            if not isinstance(args, dict):
                raise ValueError("аргументы должны быть объектом")
            res = backend.call(name, args)
            if isinstance(res, dict):
                res.pop("schedule_fresh", None)
            if isinstance(res, dict) and res.get("schedule_notice"):
                schedule_notices.append(res.pop("schedule_notice"))
        except Exception as e:
            res = {"error": f"{type(e).__name__}: {e}"}
        print(f"  [{name} {args}]")
        results.append(tool_msg(name, res))
    msgs.append(call_msg(calls))
    msgs.extend(results)


def answer():

    seen, force_text = set(), False
    for step in range(MAX_ROUNDS + 1):
        force_text = force_text or step >= MAX_ROUNDS
        text, calls = ask(force_text)
        if calls and not force_text:
            calls = [(c.get("name"), norm_args(c.get("arguments"))) for c in calls]
            key = json.dumps(calls, ensure_ascii=False, sort_keys=True, default=str)
            if any(name in BROKEN for name, _ in calls):
                print("  [битый вызов инструмента: прошу ответить без инструментов]")
                force_text = True
            elif key in seen:
                print(f"  [повтор {calls[0][0]}: прошу ответить без инструментов]")
                force_text = True
            else:
                hit = next(filter(None, (guard.check_obj(args) for _, args in calls)), None)
                if hit:
                    raise Blocked(hit)
                seen.add(key)
                run_tools(calls)
            continue
        clean = answer_text(text)
        hit = guard.check(clean or text or "")
        if hit:
            raise Blocked(hit)
        return clean or None
    return None


def say_blocked(hit, why):

    if hit["answer"]:
        print("Ишка>", hit["answer"])
    if a.debug:
        print(f"  [{why}: «{hit['phrase']}» из группы «{hit['group']}»]")


def turn(q):

    msgs.append({"role": "user", "content": q})
    forget_old(KEEP_TURNS)
    last_raw[0] = ""
    schedule_notices.clear()
    snap = conv.state()
    conv.new_turn()
    try:
        text, err = answer(), None
    except (ContextOverflow, ServerError) as e:
        text, err = None, e
    except KeyboardInterrupt:
        text, err = None, "прервано"
        print("  [прервано]")
    except Blocked as e:
        u = max(i for i, x in enumerate(msgs) if x["role"] == "user")
        if any(x["role"] == "tool" for x in msgs[u:]):
            msgs.append({"role": "assistant", "content": e.hit["answer"] or guard.answer})

            conv.restore(dict(snap, turn=conv.turn))
        else:
            del msgs[u:]
            conv.restore(snap)
        say_blocked(e.hit, "запретная фраза в ответе модели")
        return True
    if text:
        text = "\n".join([*dict.fromkeys(schedule_notices), text])
        msgs.append({"role": "assistant", "content": text})
        print("Ишка>", text)
        return True

    del msgs[max(i for i, x in enumerate(msgs) if x["role"] == "user") :]
    conv.restore(snap)
    print("Ишка>", FALLBACK)
    if isinstance(err, Exception):
        print(f"  [ошибка сервера: {err}]")
    elif not err:
        print(
            f"  [сырой ответ модели: {last_raw[0][:300]!r}]"
            if last_raw[0].strip()
            else "  [модель вернула пустой ответ]"
        )
    return False


BRIEF_FROM, BRIEF_TO = dt.time(7, 30), dt.time(12, 0)
brief_day = [acc.get("brief_date")]
brief_retry = [0, None]
told = set()
TG_GRACE = 2


def tick():

    global now
    printed = False
    if not a.now:
        day, now = now.date(), dt.datetime.now().replace(second=0, microsecond=0)
        backend.now = now
        msgs[0] = system(now, backend.profile)
        if now.date() != day:
            msgs[1:] = [
                tool_msg(m["name"], with_words(json.loads(m["content"]), now))
                if m["role"] == "tool"
                else m
                for m in msgs[1:]
            ]
    cur = None if a.now else store.account(account_id=acc["id"])
    due = backend.due_reminders(delete=False)
    if cur and cur.get("tg_chat_id"):
        late = (now - dt.timedelta(minutes=TG_GRACE)).strftime("%Y-%m-%d %H:%M")
        due = [r for r in due if r["fire_at"] <= late]
    if due and not a.now:
        store.delete_notes(acc["id"], [r["id"] for r in due])
    for r in due:
        key = json.dumps(r, sort_keys=True)
        if key not in told:
            told.add(key)
            print(reminder_line(r))
            printed = True
    if cur and (cur.get("brief_date") or "") > (brief_day[0] or ""):
        brief_day[0] = cur["brief_date"]
    today = now.date().isoformat()
    if (
        BRIEF_FROM <= now.time() < BRIEF_TO
        and brief_day[0] != today
        and (brief_retry[1] is None or now >= brief_retry[1])
    ):
        ok = turn("[авто] утренний брифинг")
        printed = True
        brief_retry[0] += not ok
        if ok or brief_retry[0] >= 3:
            brief_day[0], brief_retry[:] = today, [0, None]
            if ok and not a.now:
                store.set_brief_date(acc["id"], today)
        else:
            brief_retry[1] = now + dt.timedelta(minutes=5)
    return printed


IDLE_CHECK = 60


def read_line(prompt):

    if os.name == "nt" or not sys.stdin.isatty():
        return input(prompt)
    print(prompt, end="", flush=True)
    while not select.select([sys.stdin], [], [], IDLE_CHECK)[0]:
        if tick():
            print(prompt, end="", flush=True)
    line = sys.stdin.readline()
    if not line:
        raise EOFError
    return line.rstrip("\n")


guard_error = [None]


tick()
while True:
    try:
        q = unicodedata.normalize("NFC", read_line("ты> "))
    except (EOFError, KeyboardInterrupt):
        break
    hit = guard.check(q)
    if guard.error != guard_error[0]:
        guard_error[0] = guard.error
        if guard.error:
            print(f"  [{guard.error}]")
    if hit:
        say_blocked(hit, "запретная фраза в вопросе")
        continue
    tick()
    turn(q)
    tick()
