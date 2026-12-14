#!/usr/bin/env python3
"""Stop-хук для разбора хода.

Читает транскрипт сессии, считает метрики последнего хода (модель, effort,
итерации, инструменты, токены, кэш, время), выбирает линзы разбора по данным
хода и журналу пройденного и возвращает всё модели через additionalContext с
просьбой написать разбор по скиллу turn-debrief.

Когда разбор написан, Stop срабатывает ещё раз. Тогда хук читает из разбора
строку «**Журнал:** линза → уровень; ...» и записывает её в журнал. Учёт ведёт
код, модель только сообщает, что объяснила.

Разбор не запрашивается, если:
- хук уже продолжал этот ход (stop_hook_active);
- в последнем ответе уже есть «### Разбор хода»;
- пользователь написал «без разбора»;
- ход короткий (без инструментов, мало выхода, короткий ответ);
- выключено переменной TURN_DEBRIEF=0.
Любая ошибка пишется в turn-metrics.log, а хук выходит с кодом 0: он никогда
не должен ломать работу.
"""
import collections
import datetime
import json
import os
import re
import sys

MARKER = "### Разбор хода"
JOURNAL_RE = re.compile(r"\*\*Журнал:\*\*\s*(.+)")
JOURNAL_ITEM_RE = re.compile(r"([a-z][a-z-]*)\s*(?:→|->)\s*([0-3])")

# id -> (название, раздел книги). Порядок - порядок ротации, когда ход
# ничем особым не отличился: от базового к продвинутому.
LENSES = collections.OrderedDict([
    ("agent-loop", ("Агентный цикл", "Агенты; Workflow или агент")),
    ("prompting", ("Промпт", "Prompting и контекст")),
    ("context", ("Контекстное окно", "Context engineering")),
    ("tools", ("Вызов инструментов", "Tool calling и права")),
    ("reasoning", ("Reasoning и effort", "Reasoning")),
    ("caching", ("Кэш промпта", "Стоимость и задержка")),
    ("cost", ("Стоимость и задержка", "Стоимость и задержка")),
    ("subagents", ("Сабагенты", "Сабагенты и мультиагентность")),
    ("mcp", ("MCP и отложенные инструменты", "MCP")),
    ("memory", ("Память и состояние", "Memory и state")),
    ("guardrails", ("Права и хуки", "Guardrails; Human-in-the-loop")),
    ("evals", ("Проверка результата", "Evaluation и AI-ревью в CI")),
    ("observability", ("Трейс хода", "Observability и трейсинг")),
])
LEVELS = {
    0: "не встречалось",
    1: "знакомство: что это",
    2: "механизм: почему так работает",
    3: "применение: как сделать в своём агенте",
}
MAX_LENSES = 2
META = "_meta"  # служебная запись журнала: счётчик разборов
REPEAT_AFTER = int(os.environ.get("TURN_DEBRIEF_REPEAT_AFTER", "5"))  # пауза для пройденной темы, в разборах


def parse_ts(s):
    try:
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def is_human_prompt(entry):
    if entry.get("type") != "user" or entry.get("isSidechain"):
        return False
    origin = entry.get("origin")
    if origin:
        return origin.get("kind") == "human"
    return is_legacy_cli_prompt(entry)


def is_legacy_cli_prompt(entry):
    """Промпт человека в старом терминальном Claude Code.

    Старые версии CLI не пишут поле origin. Там промпт человека - обычный
    текст пользователя: не служебная запись (isMeta), не результат
    инструмента и не вставка харнесса (команды, напоминания начинаются с «<»).
    Только для entrypoint "cli": в приложении такие записи без origin -
    служебные (например, загрузка скилла).
    """
    if entry.get("entrypoint") != "cli" or entry.get("isMeta"):
        return False
    content = entry.get("message", {}).get("content", "")
    if isinstance(content, list):
        if any(b.get("type") == "tool_result" for b in content):
            return False
        content = " ".join(b.get("text", "") for b in content if b.get("type") == "text")
    text = content.lstrip()
    return bool(text) and not text.startswith("<") and not text.startswith("Base directory for this skill")


def automated_origin(entry):
    """Ход начал не человек, а харнесс: планировщик, /loop, уведомление о задаче.

    Такие записи в транскрипте - сообщения пользователя с origin.kind
    "task-notification" (у запусков по расписанию ещё subkind
    "scheduled-trigger"). Возвращает короткое название источника или None.
    """
    if entry.get("type") != "user" or entry.get("isSidechain"):
        return None
    origin = entry.get("origin") or {}
    if origin.get("kind") != "task-notification":
        return None
    if origin.get("subkind") == "scheduled-trigger" or origin.get("fireReason") == "scheduled":
        return "scheduled"
    return "task-notification"


def prompt_text(entry):
    c = entry.get("message", {}).get("content", "")
    if isinstance(c, str):
        return c
    return " ".join(b.get("text", "") for b in c if b.get("type") == "text")


def result_text(block):
    c = block.get("content")
    if isinstance(c, list):
        return " ".join(x.get("text", "") for x in c if isinstance(x, dict))
    return str(c or "")


def classify_error(text):
    """Вид ошибки в результате инструмента.

    exit_code - команда завершилась с ненулевым кодом. Это не всегда сбой:
                grep без совпадений и ls отсутствующего файла тоже дают код 1.
    denied    - харнесс не дал разрешения на вызов.
    bad_call  - модель вызвала инструмент неправильно (схема, аргументы).
    failed    - инструмент не смог выполнить работу.
    """
    t = text.lstrip()
    if t.startswith("Exit code"):
        return "exit_code"
    if t.startswith("Permission to use") or "permission" in t[:200].lower() and "denied" in t[:200].lower():
        return "denied"
    if "<tool_use_error>" in t or "InputValidationError" in t:
        return "bad_call"
    return "failed"


def started_by_agent(entries):
    """Сессию начал агент, а не человек: первый промпт сессии пришёл с
    turnOrigin "host_synthetic" (так приложение помечает бриф, с которым
    одна сессия запускает другую)."""
    for e in entries:
        if e.get("type") != "user" or e.get("isSidechain") or e.get("isMeta"):
            continue
        content = e.get("message", {}).get("content")
        if isinstance(content, list) and any(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in content
        ):
            continue
        return e.get("turnOrigin") == "host_synthetic"
    return False


def collect(path):
    entries = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                entries.append(json.loads(line))
            except ValueError:
                continue

    if started_by_agent(entries):
        # Сессию запустил другой агент (start_session): разбор в ней не нужен.
        return {"automated": "agent-session"}

    start = None
    for i in range(len(entries) - 1, -1, -1):
        source = automated_origin(entries[i])
        if source:
            # Последним ход начал харнесс: разбор не нужен, человек этот ход не задавал.
            return {"automated": source}
        if is_human_prompt(entries[i]):
            start = i
            break
    if start is None:
        return None

    turn = entries[start:]
    prompt = prompt_text(entries[start])

    calls = collections.OrderedDict()  # message.id -> последняя запись (usage повторяется по блокам)
    tools = collections.Counter()
    models, efforts = set(), set()
    errors = collections.Counter()
    t_end = None
    for e in turn:
        if e.get("isSidechain"):
            continue
        msg = e.get("message") or {}
        if e.get("type") == "user" and isinstance(msg.get("content"), list):
            for b in msg["content"]:
                if b.get("type") == "tool_result" and b.get("is_error"):
                    errors[classify_error(result_text(b))] += 1
            continue
        if e.get("type") != "assistant":
            continue
        calls[msg.get("id") or e.get("uuid")] = e
        models.add(msg.get("model", "?"))
        if e.get("effort"):
            efforts.add(str(e["effort"]))
        for b in msg.get("content", []):
            if b.get("type") == "tool_use":
                tools[b.get("name", "?")] += 1
        t_end = parse_ts(e.get("timestamp", "")) or t_end

    tok = collections.Counter()
    last_ctx = 0
    for e in calls.values():
        u = e.get("message", {}).get("usage") or {}
        tok["input"] += u.get("input_tokens", 0)
        tok["cache_read"] += u.get("cache_read_input_tokens", 0)
        tok["cache_write"] += u.get("cache_creation_input_tokens", 0)
        tok["output"] += u.get("output_tokens", 0)
        tok["thinking"] += (u.get("output_tokens_details") or {}).get("thinking_tokens", 0)
        last_ctx = (
            u.get("input_tokens", 0)
            + u.get("cache_read_input_tokens", 0)
            + u.get("cache_creation_input_tokens", 0)
        )

    t_start = parse_ts(entries[start].get("timestamp", ""))
    seconds = int((t_end - t_start).total_seconds()) if t_start and t_end else None
    total_in = tok["input"] + tok["cache_read"] + tok["cache_write"]
    cache_pct = round(100 * tok["cache_read"] / total_in) if total_in else 0

    return {
        "prompt": prompt,
        "models": sorted(models),
        "efforts": sorted(efforts),
        "api_calls": len(calls),
        "tools": tools,
        "errors": errors,
        "tok": tok,
        "cache_pct": cache_pct,
        "last_ctx": last_ctx,
        "seconds": seconds,
    }


# ---------- журнал пройденного ----------

def journal_path():
    base = os.environ.get("TURN_DEBRIEF_DIR") or os.path.expanduser("~/.claude/turn-debrief")
    return os.path.join(base, "journal.json")


def load_journal():
    try:
        with open(journal_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_journal(journal):
    path = journal_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(journal, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, path)


def level_of(journal, lens):
    return int((journal.get(lens) or {}).get("level", 0))


def debriefs_count(journal):
    return int((journal.get(META) or {}).get("debriefs", 0))


def is_resting(journal, lens):
    """Пройденная тема (уровень 3) отдыхает REPEAT_AFTER разборов после показа."""
    if level_of(journal, lens) < 3:
        return False
    last = (journal.get(lens) or {}).get("last_debrief")
    return last is not None and debriefs_count(journal) - int(last) < REPEAT_AFTER


def update_journal(message):
    """Записать в журнал строку «**Журнал:** линза → уровень; ...» из разбора.

    Уровень растёт не больше чем на 1 за раз и никогда не падает: модель не
    может перепрыгнуть ступень или стереть пройденное.
    """
    match = JOURNAL_RE.search(message or "")
    if not match:
        return []
    journal = load_journal()
    today = datetime.date.today().isoformat()
    changed = []
    for lens, claimed in JOURNAL_ITEM_RE.findall(match.group(1)):
        if lens not in LENSES:
            continue
        old = level_of(journal, lens)
        new = max(old, min(int(claimed), old + 1, 3))
        entry = journal.get(lens) or {}
        entry.update({"level": new, "last": today, "count": int(entry.get("count", 0)) + 1,
                      "last_debrief": debriefs_count(journal)})
        journal[lens] = entry
        changed.append(f"{lens}={new}")
    if changed:
        save_journal(journal)
    return changed


# ---------- выбор линз ----------

def compact_window():
    try:
        return int(os.environ.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "200000"))
    except ValueError:
        return 200000


def triggered_lenses(m):
    """Линзы, которые подсказывают данные этого хода, с причиной."""
    tools = m["tools"]
    t = m["tok"]
    found = []
    if tools.get("Agent") or tools.get("Task"):
        found.append(("subagents", f"были сабагенты: {tools.get('Agent', 0) + tools.get('Task', 0)}"))
    mcp = sum(v for k, v in tools.items() if k.startswith("mcp__") and not k.startswith("mcp__ccd_"))
    if mcp or tools.get("ToolSearch"):
        found.append(("mcp", f"вызовы MCP: {mcp}, загрузок схем: {tools.get('ToolSearch', 0)}"))
    err = m["errors"]
    if err["bad_call"] or err["failed"]:
        found.append(("tools", f"сбоев инструментов: {err['failed']}, неверных вызовов: {err['bad_call']}"))
    if err["denied"]:
        found.append(("guardrails", f"отказов в разрешении: {err['denied']}"))
    total_in = t["input"] + t["cache_read"] + t["cache_write"]
    if total_in and m["cache_pct"] < 80:
        found.append(("caching", f"доля кэша всего {m['cache_pct']}%"))
    if m["last_ctx"] > compact_window() // 2:
        pct = round(100 * m["last_ctx"] / compact_window())
        found.append(("context", f"контекст занял {pct}% окна до сжатия"))
    if len(m["efforts"]) > 1:
        found.append(("reasoning", f"effort менялся внутри хода: {', '.join(m['efforts'])}"))
    elif t["output"] and t["thinking"] / t["output"] > 0.4:
        found.append(("reasoning", f"thinking - {round(100 * t['thinking'] / t['output'])}% выхода"))
    if tools.get("Skill"):
        found.append(("context", "загружался скилл"))
    if m["api_calls"] >= 8:
        found.append(("cost", f"{m['api_calls']} итераций: каждая заново читает весь контекст"))
    if not tools:
        found.append(("prompting", "ход без инструментов: всё решил промпт"))
    return found


def choose_lenses(m, journal):
    """Ровно две линзы (MAX_LENSES).

    1. Подсказанные данными хода, менее пройденные - раньше. Пройденная тема
       (уровень 3) отдыхает REPEAT_AFTER разборов после показа, а после паузы
       встаёт в очередь за непройденными: это повторение через интервалы.
    2. Свободные места добираются ротацией: наименее пройденная тема по
       порядку от базовой к продвинутой, отдыхающие - в последнюю очередь.
       Так каждый разбор учит хотя бы одному новому.
    """
    order = list(LENSES)
    picked, seen = [], set()

    candidates = []
    for lens, reason in triggered_lenses(m):
        if lens in seen or is_resting(journal, lens):
            continue
        seen.add(lens)
        candidates.append((lens, reason))
    candidates.sort(key=lambda c: level_of(journal, c[0]))  # sort стабилен: порядок причин сохраняется
    picked = candidates[:MAX_LENSES]

    taken = {lens for lens, _ in picked}
    rotation = sorted(
        (k for k in order if k not in taken),
        key=lambda k: (is_resting(journal, k), level_of(journal, k), order.index(k)),
    )
    for lens in rotation[:MAX_LENSES - len(picked)]:
        picked.append((lens, "ротация: наименее пройденная тема"))
    return picked


def render(m, hook_effort, lenses, journal):
    tools = ", ".join(f"{k}×{v}" for k, v in m["tools"].most_common()) or "нет"
    effort = ", ".join(m["efforts"]) or hook_effort or "не записан"
    t = m["tok"]
    lines = [
        "Метрики хода (посчитал Stop-хук по транскрипту; последний вызов модели мог ещё не записаться):",
        f"- модель: {', '.join(m['models']) or '?'}; effort: {effort}",
        f"- итераций агентного цикла (вызовов модели): {m['api_calls']}; время хода: {m['seconds']} с",
        f"- инструменты: {tools}",
        f"- результаты с флагом ошибки: сбой инструмента {m['errors']['failed']}, "
        f"неверный вызов {m['errors']['bad_call']}, отказ в разрешении {m['errors']['denied']}, "
        f"ненулевой код выхода команды {m['errors']['exit_code']} "
        "(не всегда сбой: grep без совпадений или ls отсутствующего файла тоже дают код 1)",
        f"- токены входа: свежие {t['input']}, из кэша {t['cache_read']}, запись в кэш {t['cache_write']} (доля кэша {m['cache_pct']}%)",
        f"- токены выхода: {t['output']}, из них thinking {t['thinking']}",
        f"- размер контекста на последнем вызове: {m['last_ctx']} токенов (окно до сжатия {compact_window()})",
        "",
        "Линзы этого хода (выбрал хук по данным и журналу):",
    ]
    for lens, reason in lenses:
        name, section = LENSES[lens]
        cur = level_of(journal, lens)
        if cur >= 3:
            task = "тема пройдена -> повтори её на новом примере или свяжи с другой линзой"
        else:
            task = f"объясняй уровень {cur + 1} ({LEVELS[cur + 1]})"
        lines.append(
            f"- {lens} «{name}» (книга: {section}); почему: {reason}; "
            f"в журнале уровень {cur} ({LEVELS[cur]}) -> {task}"
        )
    passed = ", ".join(f"{k} {level_of(journal, k)}" for k in LENSES if level_of(journal, k)) or "пока пусто"
    lines += [
        f"Журнал пройденного: {passed}.",
        "",
        "Теперь допиши разбор хода по скиллу turn-debrief, опираясь на эти цифры и линзы. "
        "Последней строкой разбора поставь «**Журнал:** <линза> → <уровень>; ...» для линз, "
        "которые ты действительно объяснил. Работу хода не повторяй и не продолжай, только разбор.",
    ]
    return "\n".join(lines)


# ---------- запуск ----------

RUNS_KEEP = 30


def log_run(data, outcome):
    """Короткий журнал последних запусков хука, без текста сообщений.

    Нужен, чтобы понять, откуда пришёл вызов (боковой чат, другая сессия):
    какие поля были на входе, какой транскрипт и что хук решил.
    """
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "turn-metrics.runs.jsonl")
    row = {
        "at": datetime.datetime.now().isoformat(timespec="seconds"),
        "session_id": data.get("session_id"),
        "transcript_path": data.get("transcript_path"),
        "hook_event_name": data.get("hook_event_name"),
        "permission_mode": data.get("permission_mode"),
        "input_keys": sorted(data.keys()),
        "outcome": outcome,
    }
    try:
        with open(path, encoding="utf-8") as f:
            rows = f.read().splitlines()[-(RUNS_KEEP - 1):]
    except OSError:
        rows = []
    rows.append(json.dumps(row, ensure_ascii=False))
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(rows) + "\n")


def trace(data, outcome):
    """Последний запуск хука - для отладки: что пришло и что решили."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "turn-metrics.last.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({
            "at": datetime.datetime.now().isoformat(),
            "input_keys": sorted(data.keys()),
            "stop_hook_active": data.get("stop_hook_active"),
            "effort": data.get("effort"),
            "outcome": outcome,
        }, f, ensure_ascii=False, indent=1)


def main():
    if os.environ.get("TURN_DEBRIEF") == "0":
        return
    data = json.load(sys.stdin)
    outcome = run(data)
    trace(data, outcome)
    log_run(data, outcome)


ASK_PHRASE = "с разбором"


def debrief_mode():
    """Когда хук просит разбор.

    ask (по умолчанию) - только если в промпте есть «с разбором»;
    always - после каждого хода, кроме коротких и «без разбора».
    Меняется переменной TURN_DEBRIEF_MODE.
    """
    mode = os.environ.get("TURN_DEBRIEF_MODE", "ask").strip().lower()
    return mode if mode in ("ask", "always") else "ask"


def is_short(m, last_message):
    """Короткий ход: без инструментов, мало выхода и короткий ответ.

    Длину ответа берём из last_assistant_message: транскрипт пишется с
    задержкой, и последний вызов модели может не попасть в токены.
    Пороги меняются переменными TURN_DEBRIEF_MIN_OUTPUT (токены выхода)
    и TURN_DEBRIEF_MIN_CHARS (символы ответа).
    """
    min_output = int(os.environ.get("TURN_DEBRIEF_MIN_OUTPUT", "400"))
    min_chars = int(os.environ.get("TURN_DEBRIEF_MIN_CHARS", "800"))
    return (
        not m["tools"]
        and m["tok"]["output"] < min_output
        and len(last_message) < min_chars
    )


def run(data):
    last = data.get("last_assistant_message") or ""
    if data.get("stop_hook_active") or MARKER in last:
        changed = update_journal(last)
        reason = "stop_hook_active" if data.get("stop_hook_active") else "debrief already in last message"
        return f"skip: {reason}" + (f"; journal: {', '.join(changed)}" if changed else "")
    path = data.get("transcript_path")
    if not path or not os.path.exists(path):
        return "skip: no transcript"
    m = collect(path)
    if not m:
        return "skip: no human prompt in transcript"
    if m.get("automated"):
        return f"skip: automated turn ({m['automated']})"
    prompt = m["prompt"].lower()
    if "без разбора" in prompt:
        return "skip: user asked for no debrief"
    asked = ASK_PHRASE in prompt
    if debrief_mode() == "ask":
        if not asked:
            return "skip: not asked (mode ask)"
    elif not asked and is_short(m, last):
        return "skip: short turn"
    eff = data.get("effort")
    hook_effort = eff.get("level") if isinstance(eff, dict) else eff
    journal = load_journal()
    meta = journal.get(META) or {}
    meta["debriefs"] = int(meta.get("debriefs", 0)) + 1
    journal[META] = meta
    save_journal(journal)
    lenses = choose_lenses(m, journal)
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "Stop",
            "additionalContext": render(m, hook_effort, lenses, journal),
        }
    }, ensure_ascii=False))
    return "emitted metrics; lenses: " + ", ".join(l for l, _ in lenses)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        log = os.path.join(os.path.dirname(os.path.abspath(__file__)), "turn-metrics.log")
        with open(log, "a", encoding="utf-8") as f:
            f.write(datetime.datetime.now().isoformat() + "\n" + traceback.format_exc() + "\n")
    sys.exit(0)
