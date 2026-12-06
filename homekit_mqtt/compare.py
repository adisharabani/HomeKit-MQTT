"""Compare this bridge's feed with another one of the same layout (HomePad's homekit/…): the layout
($structure: accessories and characteristics by id, and their topics) and the retained values.

Pure: `compare()` takes what was heard under each prefix, {topic without the prefix: payload}.
"""

from __future__ import annotations

import json


def _num(v: str) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def same_value(a: str, b: str, step: float | None = None) -> bool:
    """Equal as text, or as numbers (1 = 1.0 = true; within the characteristic's step, or 0.05,
    for readings two readers round differently)."""
    if a == b:
        return True
    words = {"true": "1", "false": "0"}
    x, y = _num(words.get(a.lower(), a)), _num(words.get(b.lower(), b))
    if x is None or y is None:
        return False
    return abs(x - y) <= max(float(step or 0), 0.05) + 1e-9


def _structure(feed: dict[str, str], prefix: str) -> dict:
    try:
        s = json.loads(feed.get("$structure") or "{}")
    except ValueError:
        s = {}
    rooms = {r["id"]: r["name"] for r in s.get("rooms") or []}
    accs = {a["id"]: f"{rooms.get(a.get('room_id'), '?')}/{a.get('name')}" for a in s.get("accessories") or []}
    chars = {}
    for c in s.get("characteristics") or []:
        t = str(c.get("topic") or "")
        chars[c["id"]] = {"topic": t[len(prefix):] if t.startswith(prefix) else t, "type": c.get("type"),
                          "format": c.get("format"), "writable": bool(c.get("writable")), "step": c.get("step")}
    return {"accessories": accs, "chars": chars, "scenes": {x["name"] for x in s.get("scenes") or []}}


def compare(ours: dict[str, str], theirs: dict[str, str], our_prefix: str, their_prefix: str) -> dict:
    a, b = _structure(ours, our_prefix), _structure(theirs, their_prefix)
    r: dict = {"have_structures": bool(a["chars"]) and bool(b["chars"])}
    r["accessories"] = {"both": len(a["accessories"].keys() & b["accessories"].keys()),
                        "only_ours": sorted(v for k, v in a["accessories"].items() if k not in b["accessories"]),
                        "only_theirs": sorted(v for k, v in b["accessories"].items() if k not in a["accessories"])}
    both = a["chars"].keys() & b["chars"].keys()
    r["characteristics"] = {
        "both": len(both),
        "only_ours": sorted(c["topic"] for k, c in a["chars"].items() if k not in b["chars"]),
        "only_theirs": sorted(c["topic"] for k, c in b["chars"].items() if k not in a["chars"]),
        "topic_differs": sorted(f"{a['chars'][k]['topic']}  ≠  {b['chars'][k]['topic']}" for k in both
                                if a["chars"][k]["topic"] != b["chars"][k]["topic"]),
        "meta_differs": sorted(f"{a['chars'][k]['topic']}: {f} {a['chars'][k][f]!r} ≠ {b['chars'][k][f]!r}"
                               for k in both for f in ("type", "format", "writable") if a["chars"][k][f] != b["chars"][k][f])}
    r["scenes"] = {"only_theirs": sorted(b["scenes"] - a["scenes"]), "only_ours": sorted(a["scenes"] - b["scenes"])}
    # values: for the characteristics both have, by their own topic in each feed
    same = differ = 0
    diffs, no_ours, no_theirs = [], [], []
    for k in both:
        ta, tb = a["chars"][k]["topic"], b["chars"][k]["topic"]
        va, vb = ours.get(ta), theirs.get(tb)
        if a["chars"][k]["type"] == "Programmable Switch Event":
            continue                    # a button has presses, not a state to compare
        if va is None and vb is None:
            continue
        if va is None:
            no_ours.append(f"{tb} = {vb}")
        elif vb is None:
            no_theirs.append(f"{ta} = {va}")
        elif same_value(va, vb, a["chars"][k]["step"]):
            same += 1
        else:
            differ += 1
            diffs.append(f"{ta}: ours {va}  theirs {vb}")
    r["values"] = {"same": same, "differ": sorted(diffs), "missing_ours": sorted(no_ours), "missing_theirs": sorted(no_theirs)}
    reach_a = {t[: -len("/$reachable")]: v for t, v in ours.items() if t.endswith("/$reachable")}
    reach_b = {t[: -len("/$reachable")]: v for t, v in theirs.items() if t.endswith("/$reachable")}
    r["reachable"] = {"ours": len(reach_a), "theirs": len(reach_b),
                      "only_ours": sorted(reach_a.keys() - reach_b.keys()),
                      "only_theirs": sorted(reach_b.keys() - reach_a.keys()),
                      "same": sum(1 for p in reach_a.keys() & reach_b.keys() if reach_a[p] == reach_b[p]),
                      "differ": sorted(f"{p}: ours {reach_a[p]}  theirs {reach_b[p]}" for p in reach_a.keys() & reach_b.keys()
                                       if reach_a[p] != reach_b[p])}
    r["status"] = {"ours": ours.get("$status"), "theirs": theirs.get("$status")}
    return r


def render(r: dict, ours: str, theirs: str, limit: int = 40) -> str:
    out = [f"{ours}: {r['status']['ours'] or 'no $status'}    {theirs}: {r['status']['theirs'] or 'no $status'}"]
    if not r["have_structures"]:
        out.append("One of the feeds has no $structure: nothing to compare the layout by.")

    def block(title: str, items: list[str]) -> None:
        if items:
            out.append(f"\n{title}: {len(items)}")
            out.extend(f"  {x}" for x in items[:limit])
            if len(items) > limit:
                out.append(f"  … and {len(items) - limit} more")

    acc, ch, v = r["accessories"], r["characteristics"], r["values"]
    out.append(f"accessories in both: {acc['both']}    values (characteristics) in both: {ch['both']}")
    out.append(f"values equal: {v['same']}    different: {len(v['differ'])}    reachable equal: {r['reachable']['same']}, "
               f"different: {len(r['reachable']['differ'])}")
    block(f"accessories only in {ours}", acc["only_ours"])
    block(f"accessories only in {theirs}", acc["only_theirs"])
    block(f"values only in {ours}", ch["only_ours"])
    block(f"values only in {theirs}", ch["only_theirs"])
    block("same id, different topic", ch["topic_differs"])
    block("same id, different type / format / writable", ch["meta_differs"])
    block("different values right now", v["differ"])
    block(f"{theirs} has a value, {ours} has none", v["missing_ours"])
    block(f"{ours} has a value, {theirs} has none", v["missing_theirs"])
    block("reachable differs", r["reachable"]["differ"])
    out.append(f"reachable topics: {r['reachable']['ours']} ours, {r['reachable']['theirs']} theirs")
    block("reachable only ours", r["reachable"]["only_ours"])
    block("reachable only theirs", r["reachable"]["only_theirs"])
    block(f"scenes only in {theirs} (declare them in this bridge's config to keep them)", r["scenes"]["only_theirs"])
    return "\n".join(out)
