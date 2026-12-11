"""Draw the ssRF loop for the README: python make_ssrf_loop_svg.py ssrf_loop.svg (colours match the timing panel of the RF GUI)."""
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
add('<rect x="165" y="24" width="890" height="160" rx="16" fill="#eef3fb" stroke="#c9d7ee"/>')
text(187, 50, "NMR COMPUTER", 12, "#41689f", "bold", "start")
add('<rect x="165" y="196" width="890" height="300" rx="16" fill="#eef7f1" stroke="#c6e2cf"/>')
text(187, 222, "RF COMPUTER", 12, "#3a7d52", "bold", "start")

# NMR computer: LabVIEW only
box(200, 66, 200, 64, "LabVIEW", "SaveData.vi saves the event")
# the NMR data file (cylinder): still written, the loop does not read it
cx, cy, rw, rh, ch = 640, 138, 78, 8, 32
add(f'<path d="M {cx - rw} {cy} v {ch} a {rw} {rh} 0 0 0 {2 * rw} 0 v {-ch}" fill="#fafbfc" stroke="#c3cad5" '
    f'stroke-width="1.2" filter="url(#shadow)"/>')
add(f'<ellipse cx="{cx}" cy="{cy}" rx="{rw}" ry="{rh}" fill="#fafbfc" stroke="#c3cad5" stroke-width="1.2"/>')
text(cx, cy + 25, "NMR data file", 13, INK, "bold")
arrow([(300, 130), (300, 158), (558, 158)])
text(308, 176, "also saved (not read by the loop)", 10.5, INK2, anchor="start")

# LabVIEW sends the event itself, straight to the RF server
arrow([(400, 98), (945, 98), (945, 294)], LINE, 2.2)
text(672, 86, "TRIG,&lt;event&gt;", 13, INK, "bold", font=MONO)
text(672, 118, "SendRFTrigger.vi: the event's numbers over TCP, after the save", 10.5, INK2)

# RF computer: the server's steps, right to left
text(630, 270, "RF server (tcp_run_power_profile.py, started by the GUI)", 11.5, INK2, font=MONO)
box(850, 298, 190, 66, "read event", "TRIG,&lt;event&gt; parsed", accent=READ)
box(615, 298, 205, 66, "AI-inferred power profile", "AI model, or random / single / sine", accent=MAKE)
box(415, 298, 170, 66, "FM/AM synthesis", "profile to FM, AM voltages", accent=SYNTH)
box(220, 298, 165, 66, "card write", "NI PCIe-6321", accent=CARD)
arrow([(850, 331), (824, 331)], MAKE, 2.4)
arrow([(615, 331), (589, 331)], SYNTH, 2.4)
arrow([(415, 331), (389, 331)], CARD, 2.4)
box(220, 412, 165, 62, "MXG N5181A", "CW 32.68 MHz")
arrow([(302, 364), (302, 408)], LINE, 1.8)
text(294, 392, "FM + AM in", 10.5, INK2, anchor="end")

# watching it, never in the timed path
box(440, 412, 150, 62, "tinySA", "own program, low priority")
arrow([(385, 443), (436, 443)], LINE, 1.4, dashed=True)
box(640, 412, 400, 62, "gui_run_power_profile.py", "panels: profile, NMR event, timing, tinySA", mono=True,
    fill="#f5fbf7")
arrow([(590, 443), (636, 443)], LINE, 1.4, dashed=True)
arrow([(360, 364), (360, 388), (1000, 388), (1000, 408)], REPLY, 2.2, dashed=True)  # sent once the card has it
text(680, 382, "results to the GUI, after the card write", 10.5, REPLY, "bold")

# closing the loop
box(28, 230, 112, 56, "NMR setup", None)
arrow([(220, 443), (84, 443), (84, 290)])
text(92, 463, "RF out", 10.5, INK2, anchor="start")
arrow([(84, 230), (84, 98), (196, 98)])
text(92, 86, "NMR signal", 10.5, INK2, anchor="start")

add('</svg>')
open(sys.argv[1], "w").write("\n".join(out))
