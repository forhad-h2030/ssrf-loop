"""Draw the ssRF loop for the README: python make_ssrf_loop_svg.py ssrf_loop.svg (colors match nmr/nmr_timing_monitor.py)."""
import sys

READ, MAKE, PROTO, SYNTH, CARD, REPLY = "#56B4E9", "#CC79A7", "#E69F00", "#D55E00", "#0072B2", "#009E73"
INK, INK2, LINE = "#1f2933", "#5b6470", "#7b8494"
SANS = "'Helvetica Neue', Helvetica, Arial, sans-serif"
MONO = "'SF Mono', Menlo, Consolas, monospace"
W, H = 1080, 510
out = []


def add(s):
    out.append(s)


def text(x, y, s, size=12, color=INK, weight="normal", anchor="middle", font=SANS, halo=False):
    h = ' stroke="white" stroke-width="5" stroke-linejoin="round" paint-order="stroke"' if halo else ""
    add(f'<text x="{x}" y="{y}" font-family="{font}" font-size="{size}" font-weight="{weight}" fill="{color}" '
        f'text-anchor="{anchor}"{h}>{s}</text>')


def box(x, y, w, h, title, sub=None, accent=None, mono=False, fill="white"):
    stroke = accent or "#c3cad5"
    add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="11" fill="{fill}" stroke="{stroke}" '
        f'stroke-width="{2.2 if accent else 1.2}" filter="url(#shadow)"/>')
    cy = y + h / 2 + (-3 if sub else 5)
    text(x + w / 2, cy, title, 14 if not mono else 12.5, accent or INK, "bold", font=MONO if mono else SANS)
    if sub:
        text(x + w / 2, cy + 18, sub, 11.5, INK2)


def arrow(points, color=LINE, width=1.6, dashed=False):
    d = "M " + " L ".join(f"{x} {y}" for x, y in points)
    dash = ' stroke-dasharray="7 5"' if dashed else ""
    add(f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{width}" stroke-linejoin="round"{dash} '
        f'marker-end="url(#m{color[1:]})"/>')


add(f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">')
add('<defs><filter id="shadow" x="-10%" y="-10%" width="120%" height="140%">'
    '<feDropShadow dx="0" dy="1.5" stdDeviation="1.8" flood-color="#1f2933" flood-opacity="0.12"/></filter>')
for c in (LINE, READ, MAKE, PROTO, SYNTH, CARD, REPLY):
    add(f'<marker id="m{c[1:]}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
        f'orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="{c}"/></marker>')
add('</defs>')
add(f'<rect width="{W}" height="{H}" rx="16" fill="white"/>')

# the two computers
add('<rect x="165" y="24" width="890" height="232" rx="16" fill="#eef3fb" stroke="#c9d7ee"/>')
text(187, 50, "NMR COMPUTER", 12, "#41689f", "bold", "start")
add('<rect x="165" y="318" width="890" height="168" rx="16" fill="#eef7f1" stroke="#c6e2cf"/>')
text(187, 344, "RF COMPUTER", 12, "#3a7d52", "bold", "start")

# NMR computer
box(200, 92, 180, 64, "LabVIEW", "SaveData.vi saves the event")
box(470, 92, 260, 64, "nmr_send_power_profile.py", "client, --on-event", mono=True, fill="#f6f9fe")
box(830, 90, 210, 68, "AI-inferred power profile", "make_profile(event), random for now", accent=MAKE)
# QCV file (cylinder)
cx, cy, rw, rh, ch = 470, 196, 70, 8, 36
add(f'<path d="M {cx - rw} {cy} v {ch} a {rw} {rh} 0 0 0 {2 * rw} 0 v {-ch}" fill="#fafbfc" stroke="#c3cad5" '
    f'stroke-width="1.2" filter="url(#shadow)"/>')
add(f'<ellipse cx="{cx}" cy="{cy}" rx="{rw}" ry="{rh}" fill="#fafbfc" stroke="#c3cad5" stroke-width="1.2"/>')
text(cx, cy + 27, "QCV file", 13, INK, "bold")

arrow([(380, 124), (466, 124)])
text(423, 115, "TRIG", 12, INK, "bold")
text(423, 141, "after the save", 10.5, INK2)
arrow([(290, 156), (290, 214), (396, 214)])
text(296, 232, "writes the event", 10.5, INK2, anchor="start")
arrow([(540, 214), (590, 214), (590, 160)], READ, 2.6)
text(549, 242, "read NMR event", 12.5, "#2f8fc7", "bold", "start")
arrow([(730, 124), (826, 124)], MAKE, 2.6)
text(778, 113, "AI inference", 12.5, MAKE, "bold")

# RF computer (right to left)
box(840, 376, 205, 68, "tcp_run_power_profile.py", "server or GUI", mono=True, fill="#f5fbf7")
box(620, 376, 180, 68, "FM/AM synthesis", "profile to FM, AM voltages", accent=SYNTH)
box(395, 376, 180, 68, "card write", "NI PCIe-6321", accent=CARD)
box(220, 376, 125, 68, "MXG N5181A", "CW 32.68 MHz")
arrow([(840, 410), (804, 410)])
arrow([(620, 410), (579, 410)])
arrow([(395, 410), (349, 410)])
text(370, 466, "FM + AM in", 10.5, INK2)

# between the computers
arrow([(965, 158), (965, 372)], PROTO, 3)
text(977, 280, "protocol delay", 12.5, "#c98a00", "bold", "start")
text(977, 297, "profile over TCP", 10.5, INK2, anchor="start")
arrow([(885, 376), (885, 287), (700, 287), (700, 160)], REPLY, 2.6, dashed=True)
text(792, 279, "reply", 12.5, REPLY, "bold")
text(792, 305, "new profile driving, with timing", 10.5, INK2)

# closing the loop
box(28, 252, 112, 56, "NMR setup", None)
arrow([(220, 410), (84, 410), (84, 312)])
text(92, 430, "RF out", 10.5, INK2, anchor="start")
arrow([(84, 252), (84, 124), (196, 124)])
text(92, 112, "NMR signal", 10.5, INK2, anchor="start")

add('</svg>')
open(sys.argv[1], "w").write("\n".join(out))
