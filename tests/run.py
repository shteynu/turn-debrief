#!/usr/bin/env python3
"""Прогон сценариев Stop-хука turn-metrics.py.

Каждый сценарий: какой транскрипт, что харнесс прислал на stdin, каким был
журнал до запуска, с чего должен начинаться outcome в turn-metrics.last.json
и (по желанию) проверка журнала и вывода после запуска. Журнал каждого
сценария живёт во временной папке, настоящий журнал не трогается.

Нашёл новый пограничный случай - добавь транскрипт в transcripts/ и строку
в CASES.

Запуск: python3 tests/run.py
"""
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
HOOK = os.path.join(HERE, "..", "hooks", "turn-metrics.py")
LAST = os.path.join(HERE, "..", "hooks", "turn-metrics.last.json")
LONG_ANSWER = "а" * 900
DEBRIEF = "### Разбор хода\n...\n**Журнал:** caching → 2; subagents → 1; unknown → 3"


def level(j, lens):
    return (j.get(lens) or {}).get("level", 0)


# (название, транскрипт, поля stdin, окружение, outcome начинается с, журнал до, проверка(outcome, журнал после, stdout))
CASES = [
    ("короткий ход без инструментов", "short.jsonl",
     {"last_assistant_message": "Хорошо, оставляем так."}, {}, "skip: short turn", None, None),
    ("был вызов инструмента", "tools.jsonl",
     {"last_assistant_message": "Готово."}, {}, "emitted metrics", None, None),
    ("много токенов выхода", "longtext.jsonl",
     {"last_assistant_message": "x"}, {}, "emitted metrics", None, None),
    ("транскрипт отстал, ответ длинный", "lagging.jsonl",
     {"last_assistant_message": LONG_ANSWER}, {}, "emitted metrics", None, None),
    ("транскрипт отстал, ответ короткий", "lagging.jsonl",
     {"last_assistant_message": "ок"}, {}, "skip: short turn", None, None),
    ("порог снижен переменной", "short.jsonl",
     {"last_assistant_message": "ок"}, {"TURN_DEBRIEF_MIN_OUTPUT": "100"}, "emitted metrics", None, None),
    ("пользователь написал «без разбора»", "no-debrief.jsonl",
     {"last_assistant_message": LONG_ANSWER}, {}, "skip: user asked for no debrief", None, None),
    ("хук уже продолжал ход", "tools.jsonl",
     {"stop_hook_active": True}, {}, "skip: stop_hook_active", None, None),
    ("разбор уже в ответе", "tools.jsonl",
     {"last_assistant_message": "... ### Разбор хода ..."}, {}, "skip: debrief already in last message", None, None),
    ("effort пришёл строкой (баг 2026-12-13)", "tools.jsonl",
     {"last_assistant_message": "Готово.", "effort": "high"}, {}, "emitted metrics", None, None),
    ("effort пришёл объектом", "tools.jsonl",
     {"last_assistant_message": "Готово.", "effort": {"level": "high"}}, {}, "emitted metrics", None, None),
    ("нет промпта от человека", "no-human.jsonl",
     {"last_assistant_message": LONG_ANSWER}, {}, "skip: no human prompt in transcript", None, None),
    ("транскрипта нет на диске", "missing.jsonl",
     {"last_assistant_message": LONG_ANSWER}, {}, "skip: no transcript", None, None),

    # --- режим ask (по умолчанию): разбор только по просьбе «с разбором» ---
    ("ask: длинный ход без просьбы -> молчим", "tools.jsonl",
     {"last_assistant_message": LONG_ANSWER}, {"TURN_DEBRIEF_MODE": "ask"}, "skip: not asked (mode ask)", None, None),
    ("ask: короткий ход с просьбой -> разбор", "asked-short.jsonl",
     {"last_assistant_message": "4"}, {"TURN_DEBRIEF_MODE": "ask"}, "emitted metrics", None, None),
    ("неизвестный режим = ask", "tools.jsonl",
     {"last_assistant_message": LONG_ANSWER}, {"TURN_DEBRIEF_MODE": "maybe"}, "skip: not asked (mode ask)", None, None),
    ("always: короткий ход с просьбой -> разбор", "asked-short.jsonl",
     {"last_assistant_message": "4"}, {}, "emitted metrics", None, None),
    ("ask: после разбора журнал всё равно пишется", "tools.jsonl",
     {"last_assistant_message": "### Разбор хода\n**Журнал:** caching → 1", "stop_hook_active": True},
     {"TURN_DEBRIEF_MODE": "ask"}, "skip: stop_hook_active; journal: caching=1", None, None),

    # --- сессии, которые запустил другой агент ---
    ("сессия запущена агентом", "agent-session.jsonl",
     {"last_assistant_message": LONG_ANSWER}, {}, "skip: automated turn (agent-session)", None, None),
    ("сессия агента, человек дописал позже -> всё равно молчим", "agent-session-human-later.jsonl",
     {"last_assistant_message": LONG_ANSWER}, {}, "skip: automated turn (agent-session)", None, None),

    # --- старый терминальный Claude Code: промпт без поля origin ---
    ("старый CLI: промпт без origin -> разбор", "cli-legacy.jsonl",
     {"last_assistant_message": "Готово."}, {}, "emitted metrics", None, None),
    ("старый CLI: только команды и служебные записи -> молчим", "cli-legacy-meta-only.jsonl",
     {"last_assistant_message": LONG_ANSWER}, {}, "skip: no human prompt in transcript", None, None),
    ("приложение: запись без origin (загрузка скилла) не промпт", "desktop-skill-load.jsonl",
     {"last_assistant_message": LONG_ANSWER}, {}, "skip: no human prompt in transcript", None, None),

    # --- автоматические ходы: планировщик, /loop, уведомления ---
    ("сессия планировщика", "scheduled.jsonl",
     {"last_assistant_message": LONG_ANSWER}, {}, "skip: automated turn (scheduled)", None, None),
    ("запуск по расписанию после ходов человека (/loop)", "loop-after-human.jsonl",
     {"last_assistant_message": LONG_ANSWER}, {}, "skip: automated turn (scheduled)", None, None),
    ("ход начат уведомлением о фоновой задаче", "task-notification.jsonl",
     {"last_assistant_message": LONG_ANSWER}, {}, "skip: automated turn (task-notification)", None, None),
    ("человек написал после запуска по расписанию -> разбор", "human-after-scheduled.jsonl",
     {"last_assistant_message": LONG_ANSWER}, {}, "emitted metrics", None, None),

    # --- линзы ---
    ("сабагент -> линза subagents", "agent.jsonl",
     {"last_assistant_message": "Готово."}, {}, "emitted metrics", None,
     lambda o, j, out: "lenses: subagents" in o and "объясняй уровень 1" in out),
    ("ошибка инструмента -> линза tools", "tool-error.jsonl",
     {"last_assistant_message": "Готово."}, {}, "emitted metrics", None,
     lambda o, j, out: "tools" in o.split("lenses:")[1] and "сбой инструмента 1" in out),
    ("пройденная линза -> следующий уровень", "agent.jsonl",
     {"last_assistant_message": "Готово."}, {}, "emitted metrics", {"subagents": {"level": 1}},
     lambda o, j, out: "в журнале уровень 1" in out and "объясняй уровень 2" in out),
    ("ничего не подсказано -> ротация с наименее пройденной", "tools.jsonl",
     {"last_assistant_message": "Готово."}, {}, "emitted metrics", {"agent-loop": {"level": 2}},
     lambda o, j, out: o.endswith("lenses: prompting, context")),

    ("ненулевой код выхода -> не ошибка инструмента, линзы tools нет", "exit-code.jsonl",
     {"last_assistant_message": "Готово."}, {}, "emitted metrics", None,
     lambda o, j, out: "tools" not in o.split("lenses:")[1] and "ненулевой код выхода команды 1" in out),
    ("отказ в разрешении -> линза guardrails", "denied.jsonl",
     {"last_assistant_message": "Готово."}, {}, "emitted metrics", None,
     lambda o, j, out: "guardrails" in o.split("lenses:")[1] and "отказ в разрешении 1" in out),
    ("неверный вызов -> линза tools", "bad-call.jsonl",
     {"last_assistant_message": "Готово."}, {}, "emitted metrics", None,
     lambda o, j, out: "tools" in o.split("lenses:")[1] and "неверный вызов 1" in out),

    ("одна линза по данным -> вторая из ротации", "agent.jsonl",
     {"last_assistant_message": "Готово."}, {}, "emitted metrics", None,
     lambda o, j, out: o.endswith("lenses: subagents, agent-loop")),
    ("пройденная тема отдыхает -> уступает ротации", "agent.jsonl",
     {"last_assistant_message": "Готово."}, {},
     "emitted metrics", {"_meta": {"debriefs": 10}, "subagents": {"level": 3, "last_debrief": 9}},
     lambda o, j, out: "subagents" not in o and o.endswith("lenses: agent-loop, prompting")),
    ("пауза прошла -> пройденная тема возвращается как повторение", "agent.jsonl",
     {"last_assistant_message": "Готово."}, {},
     "emitted metrics", {"_meta": {"debriefs": 10}, "subagents": {"level": 3, "last_debrief": 5}},
     lambda o, j, out: o.endswith("lenses: subagents, agent-loop") and "повтори её на новом примере" in out),
    ("счётчик разборов растёт", "tools.jsonl",
     {"last_assistant_message": "Готово."}, {}, "emitted metrics", {"_meta": {"debriefs": 3}},
     lambda o, j, out: j["_meta"]["debriefs"] == 4),
    ("запись журнала запоминает номер разбора", "tools.jsonl",
     {"stop_hook_active": True, "last_assistant_message": "### Разбор хода\n**Журнал:** mcp → 1"}, {},
     "skip: stop_hook_active; journal:", {"_meta": {"debriefs": 7}},
     lambda o, j, out: j["mcp"]["last_debrief"] == 7),

    # --- журнал ---
    ("разбор записан -> журнал обновлён", "tools.jsonl",
     {"stop_hook_active": True, "last_assistant_message": DEBRIEF}, {}, "skip: stop_hook_active; journal:", None,
     lambda o, j, out: level(j, "caching") == 1 and level(j, "subagents") == 1 and "unknown" not in j),
    ("уровень не прыгает больше чем на 1", "tools.jsonl",
     {"stop_hook_active": True, "last_assistant_message": "### Разбор хода\n**Журнал:** caching → 3"}, {},
     "skip: stop_hook_active; journal:", {"caching": {"level": 1, "count": 1}},
     lambda o, j, out: level(j, "caching") == 2 and j["caching"]["count"] == 2),
    ("уровень не падает", "tools.jsonl",
     {"stop_hook_active": True, "last_assistant_message": "### Разбор хода\n**Журнал:** caching → 1"}, {},
     "skip: stop_hook_active; journal:", {"caching": {"level": 3}},
     lambda o, j, out: level(j, "caching") == 3),
    ("разбор без строки журнала -> журнал не трогаем", "tools.jsonl",
     {"stop_hook_active": True, "last_assistant_message": "### Разбор хода\nбез журнала"}, {},
     "skip: stop_hook_active", {"caching": {"level": 1}},
     lambda o, j, out: o == "skip: stop_hook_active" and level(j, "caching") == 1),
]


def run_case(transcript, fields, env_extra, journal_before):
    payload = {"transcript_path": os.path.join(HERE, "transcripts", transcript),
               "stop_hook_active": False}
    payload.update(fields)
    with tempfile.TemporaryDirectory() as jdir:
        jpath = os.path.join(jdir, "journal.json")
        if journal_before is not None:
            with open(jpath, "w", encoding="utf-8") as f:
                json.dump(journal_before, f)
        env = {k: v for k, v in os.environ.items() if not k.startswith("TURN_DEBRIEF")}
        env.pop("CLAUDE_CODE_AUTO_COMPACT_WINDOW", None)
        # Большинство сценариев проверяют логику после решения «разбирать»,
        # поэтому режим по умолчанию в тестах - always; сценарий может его сменить.
        env["TURN_DEBRIEF_MODE"] = "always"
        env.update(env_extra)
        env["TURN_DEBRIEF_DIR"] = jdir
        if os.path.exists(LAST):
            os.remove(LAST)
        proc = subprocess.run([sys.executable, HOOK], input=json.dumps(payload),
                              capture_output=True, text=True, env=env, timeout=15)
        outcome = None
        if os.path.exists(LAST):
            outcome = json.load(open(LAST, encoding="utf-8")).get("outcome")
        journal_after = json.load(open(jpath, encoding="utf-8")) if os.path.exists(jpath) else {}
    context = ""
    if proc.stdout.strip():
        context = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
    return proc.returncode, outcome, context, journal_after


def main():
    failed = 0
    for name, transcript, fields, env_extra, expected, journal_before, check in CASES:
        code, outcome, context, journal_after = run_case(transcript, fields, env_extra, journal_before)
        ok = (code == 0 and isinstance(outcome, str) and outcome.startswith(expected)
              and bool(context) == expected.startswith("emitted"))
        if ok and check:
            ok = bool(check(outcome, journal_after, context))
        failed += not ok
        mark = "ok  " if ok else "FAIL"
        extra = "" if ok else f"  <- outcome {outcome!r}, exit={code}, журнал {journal_after}"
        print(f"{mark} {name}{extra}")
    print(f"\n{len(CASES) - failed}/{len(CASES)} прошли")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
