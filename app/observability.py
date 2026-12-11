from collections import Counter, defaultdict
import json
import re

from app import feedback, releases
from app.errors import Conflict
from app.jsoncodec import invalid_constant

_CONTROL = re.compile(r"[\x00-\x1f]")


def _invalid(generation):
    return Conflict("Stored observations failed validation", details={"generation": generation})


def _items(generation, raw):
    """Decode one stored exposure list, rejecting anything that would poison the summary."""
    if raw == "[]":
        # Empty shots are the common case during a shortage; skip a needless decode.
        return set()
    try:
        # Stored lists contain only strings, so the object-pairs hook of the shared loader
        # is unnecessary; a plain decode keeps the concurrent read path inside its budget.
        items = json.loads(raw, parse_constant=invalid_constant)
    except (ValueError, TypeError, UnicodeError, RecursionError) as error:
        raise _invalid(generation) from error
    if type(items) is not list:
        raise _invalid(generation)
    seen = set()
    for item in items:
        if (type(item) is not str or not item.strip() or len(item) > 1024
                or _CONTROL.search(item) or item in seen):
            raise _invalid(generation)
        seen.add(item)
    return seen


def _observed_items(db, generation):
    exposure_items = {}
    impression_actors = {}
    rows = db.execute("SELECT id, actor, ids FROM impressions WHERE generation=?", (generation,))
    for row in rows:
        exposure_items[row["id"]] = _items(generation, row["ids"])
        impression_actors[row["id"]] = row["actor"]
    return exposure_items, impression_actors


def _response_counts(db, generation, exposures):
    responders = defaultdict(set)
    responder_actors = defaultdict(set)
    counts = Counter()
    rows = db.execute(
        "SELECT responses.impression,responses.item,responses.event,impressions.actor "
        "FROM responses JOIN impressions ON impressions.id=responses.impression "
        "WHERE impressions.generation=?",
        (generation,))
    for row in rows:
        key, item, event = row["impression"], row["item"], row["event"]
        if event not in feedback.EVENTS or item not in exposures.get(key, ()):
            raise _invalid(generation)
        responders[event].add(key)
        responder_actors[event].add(row["actor"])
        counts[event] += 1
    return counts, responders, responder_actors


def _rate(numerator, denominator):
    return round(numerator / denominator, 6) if denominator else None


def _summarize(db, release):
    generation = release["generation"]
    exposure_items, impression_actors = _observed_items(db, generation)
    counts, responders, responder_actors = _response_counts(db, generation, exposure_items)
    impressions = len(exposure_items)
    nonempty = sum(bool(exposed) for exposed in exposure_items.values())
    distinct = len({item for items in exposure_items.values() for item in items})
    participating = set(impression_actors.values())
    served = {impression_actors[key] for key, items in exposure_items.items() if items}
    return {"generation": generation, "impressions": impressions, "events": dict(counts),
            "exposures": sum(map(len, exposure_items.values())), "nonempty_impressions": nonempty,
            "distinct_exposed_items": distinct,
            "参与组数": len(participating),
            "空手组数": len(participating - served),
            "完工组数": len(participating & responder_actors["completed"]),
            "event_impression_rates": {event: _rate(len(responders[event]), nonempty)
                                       for event in sorted(feedback.EVENTS)},
            "empty_result_rate": _rate(impressions - nonempty, impressions)}


def _dispatch(current, previous):
    """Pick the single version the liaison should support this shift.

    Spare film clears every waiting team of one version, so serving the version with more
    empty-handed teams unlocks the most teams. When both versions leave the same number of
    teams waiting, prefer the larger waiting share: a small site where half the teams would
    sit idle all shift is the worse outcome. A complete tie keeps the active version, which
    is the one the supervisor is already reading.
    """
    if previous is None:
        return {"支援版次": current["generation"], "派员理由": "当前只有一个版次，直接支援该版空手组"}
    candidates = [("新版", current), ("前版", previous)]

    def waiting_share(summary):
        return summary["空手组数"] / summary["参与组数"] if summary["参与组数"] else 0

    label, chosen = max(candidates, key=lambda item: (item[1]["空手组数"], waiting_share(item[1])))
    other_label, other = next(item for item in candidates if item[0] != label)
    if chosen["空手组数"] > other["空手组数"]:
        reason = (f"{label}空手组{chosen['空手组数']}个，多于{other_label}{other['空手组数']}个，"
                  f"派员后开工班组最多")
    elif waiting_share(chosen) > waiting_share(other):
        reason = (f"两版空手组同为{chosen['空手组数']}个，{label}空手占比"
                  f"{_rate(chosen['空手组数'], chosen['参与组数'])}高于{other_label}"
                  f"{_rate(other['空手组数'], other['参与组数'])}，优先避免小作业点半数班组整班空等")
    else:
        reason = (f"两版空手组同为{chosen['空手组数']}个且空手占比相同，"
                  f"留在当前{label}作业点支援")
    return {"支援版次": chosen["generation"], "派员理由": reason}


def measurements(db, generation):
    release = releases.get_release(db, generation)
    current = _summarize(db, release)
    parent = release["parent"]
    previous = _summarize(db, releases.get_release(db, parent)) if parent is not None else None
    return {**current, **_dispatch(current, previous), "previous": previous,
            "delta": _delta(current, previous) if previous is not None else None}


def _delta(current, previous):
    old_rates, new_rates = previous["event_impression_rates"], current["event_impression_rates"]
    return {
        "impressions": current["impressions"] - previous["impressions"],
        "exposures": current["exposures"] - previous["exposures"],
        "events": {event: current["events"].get(event, 0) - previous["events"].get(event, 0)
                   for event in sorted(feedback.EVENTS)},
        "event_impression_rates": {event: (round(new - old_rates[event], 6)
                                           if new is not None and old_rates[event] is not None else None)
                                   for event, new in new_rates.items()},
    }
