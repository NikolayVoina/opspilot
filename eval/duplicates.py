"""python -m eval.duplicates: can we tell the same complaint from a different one?

Merging two different incidents hides one of them, so a wrong merge is worse than a missed one.
"""

import json
import sys
from typing import Any

from app.shared import MODEL, THRESHOLD, embed, same_names, similarity

# Every line within a group is the same complaint; lines of different groups never are.
# Russian lines are test data on purpose: people complain in their own language, and the same
# complaint in two languages must still be seen as one.
GROUPS = {
    "payment": [
        "почему оплата не работает",
        "Не работает оплата!!!",
        "оплата не проходит",
        "не могу оплатить заказ",
        "не получается заплатить, что случилось?",
        "why is payment not working",
        "payment doesn't work",
        "payments are failing",
    ],
    "catalog": [
        "каталог товаров не открывается",
        "не грузится каталог",
        "the catalog page is down",
    ],
    "login": ["не могу войти в аккаунт", "вход в личный кабинет не работает", "cannot log in"],
    "report": ["не формируется отчёт за месяц", "monthly report is not generated"],
    "payments-api": ["payments-api pods keep restarting", "payments-api keeps crashing"],
    "catalog-api": ["catalog-api pods keep restarting", "catalog-api keeps crashing"],
    "node-1": ["node-1 is NotReady", "node-1 went NotReady"],
    "node-2": ["node-2 is NotReady"],
    "disk": ["диск на сервере переполнен", "no space left on device"],
    "cert": ["сертификат сайта просрочен", "TLS certificate expired"],
    "refund": ["как вернуть деньги за заказ", "когда вернут деньги за отменённый заказ"],
    "paid-twice": ["с меня два раза списали деньги", "оплата списалась дважды"],
    "works": ["оплата снова работает", "payment works again"],
}


def pairs() -> list[tuple[str, str, bool]]:
    items = [(group, text) for group, texts in GROUPS.items() for text in texts]
    return [(a, b, ga == gb) for i, (ga, a) in enumerate(items) for gb, b in items[i + 1 :]]


def score() -> dict[str, Any]:
    texts = [t for group in GROUPS.values() for t in group]
    vectors = dict(zip(texts, embed(texts), strict=True))
    rows = [
        (similarity(vectors[a], vectors[b]), same_names(a, b), same, a, b) for a, b, same in pairs()
    ]
    merged = [r for r in rows if r[0] >= THRESHOLD and r[1]]
    return {
        "model": MODEL,
        "threshold": THRESHOLD,
        "wrong_merges": [(round(s, 3), a, b) for s, _, same, a, b in merged if not same],
        "same_pairs_merged": f"{sum(r[2] for r in merged)}/{sum(r[2] for r in rows)}",
        "closest_different": [
            (round(s, 3), a, b)
            for s, names, same, a, b in sorted(rows, reverse=True)
            if names and not same
        ][:6],
    }


if __name__ == "__main__":
    result = score()
    print(json.dumps(result, indent=2, ensure_ascii=False))
    sys.exit(1 if result["wrong_merges"] else 0)
