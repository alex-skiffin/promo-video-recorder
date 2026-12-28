# -*- coding: utf-8 -*-
"""Пример рецепта для игры «Тренировка космонавтов» (однофайловая HTML-игра).

Рецепт хардкор-раунда «все 99 чисел разом» (эпизод hc1, прямой счёт):
запускает режим хардкора, отключает усложнения, мешающие обзору (туман,
мелкий шрифт, перемешку), и тапает числа по порядку раз в 0.9 с. Этим
рецептом записаны все промо-ролики игры для четырёх площадок.

Сервер подхватывает модуль автоматически: examples/<name>/recipe.py с
функцией get_recipe(lang) -> dict. Вызов:
    record_video(game_url=..., preset=..., recipe_name="cosmonaut")
или свой рецепт параметром recipe (схема — recorder.RECORD_RECIPE_SCHEMA).

JS-выражения рецепта опираются на внутренние константы конкретной игры
(HARDCORE_EPISODES, elToNum, current, launchHardcore, showHintHighlight) —
для своей игры замените их на свои; структура рецепта при этом та же.
"""

NAME = "cosmonaut"


def get_recipe(lang: str) -> dict:
    return {
        "steps": [
            {"js": f"setLang('{lang}')", "wait_ms": 400},
            # Хардкор hc1: 99 чисел, прямой счёт. Убираем моды, мешающие
            # обзору в кадре: туман (fog), мелкий шрифт (tiny), перемешку
            # (shuffle). Остальные (speed, mirror, blink, teleport, fade,
            # slip, gravity) — зрелищные, остаются.
            {"js": "()=>{HARDCORE_EPISODES[1].mods = "
                    "HARDCORE_EPISODES[1].mods.filter("
                    "m => !['fog','tiny','shuffle'].includes(m));}"},
            {"js": "()=>{playSound('tap');}"},
            {"js": "()=>{launchHardcore(1);}"},
            {"selector": "#field .num", "timeout_ms": 15000, "after_ms": 800},
        ],
        "tap": {
            # Тап по текущему числу раунда + подсветка (виден прогресс).
            "js": "()=>{const el=[...document.querySelectorAll('#field .num')]"
                  ".find(e=>elToNum.get(e)===current);"
                  "if(el){el.click();showHintHighlight();}return !!el;}",
            "lead_sec": 1.0,
            "every_sec": 0.9,
        },
    }
