"""report.html: the packet as one printable page. Reads claim_packet.json only, so it can never disagree with it."""

from __future__ import annotations

import json
from html import escape
from pathlib import Path

CSS = """body{font:14px/1.4 system-ui,sans-serif;margin:24px;color:#111}h1{margin:0 0 4px}h2{margin:28px 0 8px;border-bottom:1px solid #ccc}
table{border-collapse:collapse;width:100%;margin:6px 0}td,th{border:1px solid #ddd;padding:4px 6px;text-align:left;vertical-align:top}
th{background:#f3f3f3}.muted{color:#666}.num{text-align:right;white-space:nowrap}.tag{font-size:12px;padding:1px 5px;border-radius:3px;background:#eee}
.needs_appraisal{background:#fde2c8}.unidentified{background:#eee}.high{color:#a40000}@media print{a{color:#111}}"""


def _e(x) -> str:
    return escape(str(x if x is not None else ""))


def _link(url: str, text: str) -> str:
    return f'<a href="{_e(url)}">{_e(text)}</a>' if url else '<span class="muted">none</span>'


def _price(p: dict, cur: str) -> str:
    if not p or not p.get("amount"):
        return '<span class="muted">no sourced price</span>'
    conv = f' <span class="tag">converted from {_e(p["original_amount"])} {_e(p["original_currency"])} @ {_e(p["fx_rate"])}</span>' if p.get("converted") else ""
    return f'{p["amount"]:,.2f} {_e(cur)}{conv}<br><span class="muted">{_link(p.get("url", ""), p.get("source", ""))} · {_e(p.get("retrieved_at", "")[:10])} · {_e(p.get("condition_assumed", ""))}</span>'


def render(packet: dict) -> str:
    s, r, t = packet["sweep"], packet["room"], packet["totals"]
    cur = t.get("currency", s.get("currency", ""))
    h = [f"<!doctype html><meta charset=utf-8><title>ClaimSight packet {_e(s['id'])}</title><style>{CSS}</style>",
         f"<h1>Library contents claim</h1><div class=muted>sweep {_e(s['id'])} · {_e(s['captured_at'])} · {_e(s['duration_s'])} s · "
         f"{_e(s['country'])}/{_e(cur)} · {_e(s['device'])[:80]}</div>"]

    h.append("<h2>Totals</h2><table>")
    for label, key in (("Books", "book_count"), ("Identified", "books_identified"), ("Unidentified", "books_unidentified"), ("Shelf run (m)", "shelf_run_m"),
                       (f"Books replacement ({cur})", "books_replacement_cost"), (f"Books used value ({cur})", "books_used_value"),
                       (f"Items low ({cur})", "items_replacement_cost_low"), (f"Items high ({cur})", "items_replacement_cost_high"),
                       ("Lines excluded from totals", "excluded_from_totals")):
        h.append(f"<tr><th>{label}</th><td class=num>{_e(t[key])}</td></tr>")
    h.append("</table><p class=muted>Totals are summed in code from the lines below. Only prices with a source link and retrieval date are counted; appraisal lines never are.</p>")

    h.append("<h2>Room</h2><table>")
    for label, m, ft in (("Length", "length_m", "length_ft"), ("Width", "width_m", "width_ft"), ("Height", "height_m", "height_ft")):
        h.append(f"<tr><th>{label}</th><td>{_e(r.get(m))} m · {_e(r.get(ft, ''))} ft</td></tr>")
    for label, m, ft in (("Floor area", "floor_area_m2", "floor_area_sqft"), ("Wall area (gross)", "wall_area_m2", "wall_area_sqft"), ("Shelved wall area", "shelved_wall_area_m2", "shelved_wall_area_sqft")):
        h.append(f"<tr><th>{label}</th><td>{_e(r.get(m))} m² · {_e(r.get(ft, ''))} sq ft</td></tr>")
    h.append(f"<tr><th>Scale</th><td>{_e(r.get('scale_method'))}</td></tr><tr><th>Shape</th><td>{_e(r.get('shape_method', ''))}</td></tr>"
             f"<tr><th>Confidence</th><td>{_e(r.get('confidence'))}</td></tr></table>")

    h.append("<h2>Books</h2><table><tr><th>id</th><th>shelf/pos</th><th>status</th><th>title · author (or spine text)</th><th>spine h × t (cm)</th>"
             "<th>replacement</th><th>used</th><th>frame</th></tr>")
    for b in packet["books"]:
        name = f"<b>{_e(b['title'])}</b> · {_e(b['author'])}" + (f"<br><span class=muted>{_e(b['edition'])} {_e(b['isbn'])}</span>" if b["edition"] else "") \
            if b["title"] else f'<span class=muted>spine: "{_e(b["spine_text"])}"</span>'
        h.append(f"<tr class={_e(b['status'])}><td>{_e(b['id'])}</td><td>{_e(b['shelf'])} #{_e(b['position'])}</td><td>{_e(b['status'])}<br><span class=muted>conf {_e(b['id_confidence'])}</span></td>"
                 f"<td>{name}</td><td class=num>{_e(b['spine_height_cm'])} × {_e(b['spine_thickness_cm'])}<br><span class=muted>{_e(b['dims_method'])}</span></td>"
                 f"<td>{_price(b['replacement_cost'], cur)}</td><td>{_price(b['used_value'], cur)}</td><td>{_link(b['frame_ref'], b['frame_ref'].split('/')[-1])}</td></tr>")
    h.append("</table>")

    second = [b for b in packet["books"] if b.get("prices_second_country")]
    if second:
        c2 = second[0]["prices_second_country"]
        h.append(f"<h2>Same books priced for {_e(c2['country'])} ({_e(c2['currency'])})</h2><p class=muted>Locale is a setting: same pipeline, different country code.</p>"
                 f"<table><tr><th>title</th><th>{_e(cur)} replacement</th><th>{_e(c2['currency'])} replacement</th><th>{_e(c2['currency'])} used</th></tr>")
        for b in second:
            p2 = b["prices_second_country"]
            h.append(f"<tr><td>{_e(b['title'])}</td><td>{_price(b['replacement_cost'], cur)}</td><td>{_price(p2['replacement_cost'], p2['currency'])}</td><td>{_price(p2['used_value'], p2['currency'])}</td></tr>")
        h.append("</table>")

    h.append("<h2>Other contents</h2><table><tr><th>id</th><th>category</th><th>description</th><th>w × h (cm)</th><th>status</th><th>replacement</th><th>frame</th></tr>")
    for i in packet["items"]:
        p, d = i["replacement_cost"], i["dimensions_cm"]
        cost = (f"{p['low']:,.0f}" + (f" – {p['high']:,.0f}" if p["high"] != p["low"] else "") + f" {_e(cur)}<br><span class=muted>{_link(p.get('url', ''), p.get('source', ''))}"
                + (f" · {_link(p['url_high'], 'high offer')}" if p.get("url_high") else "") + f" · {_e(p.get('retrieved_at', '')[:10])}</span>") if p.get("high") else '<span class="muted">none</span>'
        h.append(f"<tr class={_e(i['status'])}><td>{_e(i['id'])}</td><td>{_e(i['category'])}</td><td>{_e(i['description'])}<br><span class=muted>{_e(i['material'])} {_e(i['brand_model'])}</span></td>"
                 f"<td class=num>{_e(d['w'])} × {_e(d['h'])}</td><td>{_e(i['status'])}</td><td>{cost}</td><td>{_link(i['frame_ref'], i['frame_ref'].split('/')[-1])}</td></tr>")
    h.append("</table>")

    h.append("<h2>Review queue</h2><table><tr><th>ref</th><th>severity</th><th>reason</th></tr>")
    for q in packet["review_queue"]:
        h.append(f"<tr><td>{_e(q['ref_id'])}</td><td class={_e(q.get('severity'))}>{_e(q.get('severity'))}</td><td>{_e(q['reason'])}</td></tr>")
    h.append("</table>")

    led = packet.get("meta", {}).get("ledger") or {}
    if led:
        h.append("<h2>Cost and latency</h2><table><tr><th>stage</th><th>ms</th><th>model</th><th>calls</th><th>searches</th><th>USD</th></tr>")
        for st in led.get("stages", []):
            h.append(f"<tr><td>{_e(st['stage'])}</td><td class=num>{_e(st['ms'])}</td><td>{_e(st['model'])}</td><td class=num>{_e(st['calls'])}</td><td class=num>{_e(st['searches'])}</td><td class=num>{st['usd']:.4f}</td></tr>")
        h.append(f"<tr><th>total</th><th class=num>{_e(led.get('total_ms'))}</th><th></th><th></th><th class=num>{_e(led.get('total_searches'))}</th><th class=num>{led.get('total_usd', 0):.4f}</th></tr></table>"
                 f"<p class=muted>Packet ready {_e(packet['meta'].get('packet_ready_s', 'n/a'))} s after the sweep ended.</p>")
    return "\n".join(h)


def write_report(run_dir: Path) -> None:
    packet = json.loads(Path(run_dir, "claim_packet.json").read_text(encoding="utf-8"))
    Path(run_dir, "report.html").write_text(render(packet), encoding="utf-8")
