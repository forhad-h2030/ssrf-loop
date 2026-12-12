"""Draw how a sweep triggers the RF, for the README: python make_rf_trigger_svg.py rf_trigger.svg (colours match the RF GUI)."""
import sys

READ, MAKE, PROTO, SYNTH, CARD, REPLY = "#56B4E9", "#CC79A7", "#E69F00", "#D55E00", "#0072B2", "#009E73"
MARGIN = "#7b3fa0"
INK, INK2, LINE = "#1f2933", "#5b6470", "#7b8494"
SANS = "'Helvetica Neue', Helvetica, Arial, sans-serif"
MONO = "'SF Mono', Menlo, Consolas, monospace"
W, H = 1080, 470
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
for c in (LINE, READ, MAKE, PROTO, SYNTH, CARD, REPLY, MARGIN):
    add(f'<marker id="m{c[1:]}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
        f'orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="{c}"/></marker>')
add('</defs>')
add(f'<rect width="{W}" height="{H}" rx="16" fill="white"/>')

# the two computers
add('<rect x="20" y="20" width="1040" height="170" rx="16" fill="#eef3fb" stroke="#c9d7ee"/>')
text(42, 46, "NMR COMPUTER: LabVIEW, every sweep", 12, "#41689f", "bold", "start")
add('<rect x="20" y="218" width="1040" height="232" rx="16" fill="#eef7f1" stroke="#c6e2cf"/>')
text(1038, 244, "RF COMPUTER: Trigger server (started from the RF GUI)", 12, "#3a7d52", "bold", "end")

# NMR computer: one sweep
box(45, 88, 200, 70, "time stamp", "t_start, just before measuring")
box(285, 88, 210, 70, "measure the sweep", "the ADC reads every step")
box(535, 88, 190, 70, "SaveData.vi", "saves the sweep (Save on)")
box(765, 88, 270, 70, "SendRFTrigger.vi", "TRIG,numbers ; t_start, t_send")
for x0, x1 in ((245, 285), (495, 535), (725, 765)):
    arrow([(x0, 123), (x1 - 2, 123)])
arrow([(900, 88), (900, 66), (145, 66), (145, 86)], dashed=True)
text(520, 60, "next sweep starts right away (no wait for the RF)", 11.5, INK2, halo=True)

# over the network
arrow([(900, 158), (900, 204), (130, 204), (130, 278)], color=INK, width=1.8)
text(515, 199, "one line per sweep over the lab network (RF-Soft-Trigger on)", 12, INK, "bold", halo=True)

# RF computer: the steps (the timing panel's colours)
steps = ((45, 170, "read event", None, READ), (255, 200, "make profile", "AI-inferred, or the mode chosen", MAKE),
         (495, 170, "FM/AM synthesis", None, SYNTH), (695, 160, "card write", "NI card", CARD),
         (895, 140, "MXG", "RF out", None))
for x, w, title, sub, col in steps:
    box(x, 280, w, 62, title, sub, col)
for (x, w, *_), (nx, *_) in zip(steps, steps[1:]):
    arrow([(x + w, 311), (nx - 2, 311)])
text(470, 268, "event to RF: about 6 ms", 11.5, INK2, halo=True)

# margin and the GUI
arrow([(775, 342), (775, 365), (600, 365), (600, 378)], color=MARGIN)
box(45, 380, 640, 58, "margin = t_start of the next sweep − RF ready", "RF ready: card write + samples queued in the card + one pass; clocks matched with t_send", MARGIN)
box(725, 380, 310, 58, "RF GUI: Timing panel", "steps, time between events, margin")
arrow([(685, 409), (723, 409)])

add("</svg>")
open(sys.argv[1], "w").write("\n".join(out))
