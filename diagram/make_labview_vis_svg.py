"""Draw the two LabVIEW VIs of the RF trigger for labview/README.md: python make_labview_vis_svg.py labview_vis.svg"""
"""LabVIEW-style sketch of the SendRFTrigger.vi change (t_start, t_send). Not a real VI: a guide for wiring."""
import sys
W, H = 1500, 900
NUM, STR, BOOL, REF, ERR, PATH = "#E07A1F", "#E04FA0", "#2E9E3E", "#1F6B4F", "#B8A01A", "#1E8C8C"
INK, INK2 = "#1f2933", "#5b6470"
SANS = "'Helvetica Neue', Helvetica, Arial, sans-serif"
MONO = "'SF Mono', Menlo, Consolas, monospace"
o = []
def add(s): o.append(s)
def text(x, y, s, size=13, color=INK, weight="normal", anchor="middle", font=SANS):
    add(f'<text x="{x}" y="{y}" font-family="{font}" font-size="{size}" font-weight="{weight}" fill="{color}" text-anchor="{anchor}">{s}</text>')
def node(x, y, w, h, title, sub=None, fill="#fff8e6", stroke="#9a7b2f", new=False):
    add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="4" fill="{fill}" stroke="{"#d81b60" if new else stroke}" stroke-width="{2.6 if new else 1.4}"/>')
    text(x + w / 2, y + (h / 2 + 4 if not sub else h / 2 - 3), title, 12.5, INK, "bold")
    if sub:
        text(x + w / 2, y + h / 2 + 13, sub, 10.5, INK2)
def const(x, y, w, s, color):
    add(f'<rect x="{x}" y="{y}" width="{w}" height="22" rx="2" fill="white" stroke="{color}" stroke-width="1.6"/>')
    text(x + w / 2, y + 15, s, 11.5, color, "bold", font=MONO)
def wire(pts, color, width=2.2, double=False):
    d = "M " + " L ".join(f"{x} {y}" for x, y in pts)
    if double:
        add(f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{width + 3}"/>')
        add(f'<path d="{d}" fill="none" stroke="white" stroke-width="{width - 0.6}"/>')
    else:
        add(f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{width}"/>')
def term(x, y, label, color, side="left"):
    add(f'<rect x="{x - 9}" y="{y - 8}" width="18" height="16" rx="2" fill="{color}"/>')
    if side == "left":
        text(x - 14, y + 4, label, 12, INK, "bold", "end")
    else:
        text(x + 14, y + 4, label, 12, INK, "bold", "start")
def frame(x, y, w, h, label=None, fill="#f1f1f1", stroke="#8a8a8a", width=6):
    add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="{fill}" stroke="{stroke}" stroke-width="{width}"/>')
    if label:
        add(f'<rect x="{x + w / 2 - 60}" y="{y - 13}" width="120" height="22" fill="white" stroke="#555" stroke-width="1.2"/>')
        text(x + w / 2, y + 3, label, 12, INK, "bold")
def new_tag(x, y, s="NEW"):
    add(f'<rect x="{x}" y="{y}" width="40" height="18" rx="9" fill="#d81b60"/>')
    text(x + 20, y + 13, s, 10.5, "white", "bold")


W, H = 1500, 1010
add(f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">')
add(f'<rect width="{W}" height="{H}" fill="white"/>')
def glob(x, y, w, label, color=NUM, write=True, new=True):
    add(f'<rect x="{x}" y="{y}" width="{w}" height="28" rx="3" fill="white" stroke="{"#d81b60" if new else color}" stroke-width="{2.6 if new else 1.6}"/>')
    add(f'<circle cx="{x + 14}" cy="{y + 14}" r="7" fill="#2b6cb0"/>')
    text(x + 24 + (w - 24) / 2, y + 19, label + (" ▸" if not write else ""), 12, color, "bold")
    if write:
        add(f'<path d="M {x} {y + 14} l -9 -6 v 12 z" fill="{color}"/>')

# ---------------- part 1: NMRFMswitch.vi
text(30, 36, "1  NMRFMswitch.vi: the time just before each sweep is measured (pink: the time stamp)", 17, INK, "bold", "start")
frame(40, 60, 1420, 380, None, fill="#f7f7f7", stroke="#6d6d6d", width=6)
add('<rect x="48" y="66" width="22" height="20" fill="white" stroke="#1F4E9A" stroke-width="1.6"/>'); text(59, 81, "N", 12, "#1F4E9A", "bold")
text(80, 82, "# of Sweeps loop: one iteration = one sweep = one event", 12, INK2, "normal", "start")
frame(470, 120, 560, 250, None, fill="#ececec", stroke="#7a7a7a", width=5)
# wires
wire([(250, 245), (478, 245)], NUM, 2.4)
wire([(290, 245), (290, 330), (310, 330)], NUM, 2.4)
wire([(1030, 245), (1100, 245)], NUM, 2.6, double=True)
wire([(1270, 245), (1300, 245)], NUM, 2.6, double=True)
# boxes
node(60, 218, 190, 54, "High Resolution", "Relative Seconds.vi", fill="#fde7d3", new=True)
add('<rect x="470" y="236" width="16" height="18" fill="#E07A1F" stroke="#d81b60" stroke-width="2"/>')
text(380, 236, "t_start", 12, NUM, "bold")
glob(310, 316, 150, "Sweep start")
text(385, 362, "global write (Global 2.vi)", 10.5, INK2)
text(750, 150, "Data-taking loop (N = # phase steps)", 13, INK, "bold")
text(750, 168, "\"Set D/A converters, collect data, step frequency upwards\"", 11.5, INK2)
node(640, 215, 220, 60, "Netburner_cntlTCP.vi", "reads the ADC at each step")
text(750, 316, "the tunnel on its left border: the loop starts only after", 11, "#d81b60", "normal")
text(750, 332, "t_start is read, just before the first ADC read", 11, "#d81b60", "normal")
node(1100, 215, 170, 60, "Header + Data", "Build Array")
node(1300, 210, 140, 70, "SaveData.vi", "SendRFTrigger inside")
text(110, 410, "Sweep start: a numeric (DBL) global in Global 2.vi, next to RF-Soft-Trigger. Both sit inside the # of Sweeps loop,", 12, INK2, "normal", "start")
text(110, 426, "left of the data-taking loop, so the time is taken once per sweep.", 12, INK2, "normal", "start")

# ---------------- part 2: SendRFTrigger.vi (minimal)
yo = 470
text(30, yo + 26, "2  SendRFTrigger.vi (called by SaveData.vi after the sweep is saved; pink: the times)", 17, INK, "bold", "start")
frame(330, yo + 60, 1130, 400, None, fill="#efefef", stroke="#6d6d6d", width=7)
wire([(195, yo + 120), (430, yo + 120)], NUM, 2.6, double=True)
wire([(580, yo + 120), (1230, yo + 120), (1230, yo + 175), (1250, yo + 175)], STR, 2.4)
wire([(1090, yo + 92), (1210, yo + 92), (1210, yo + 160), (1250, yo + 160)], STR, 2.2)
wire([(890, yo + 232), (930, yo + 232), (930, yo + 262), (960, yo + 262)], NUM, 2.4)
wire([(900, yo + 320), (930, yo + 320), (930, yo + 282), (960, yo + 282)], NUM, 2.4)
wire([(1080, yo + 272), (1230, yo + 272), (1230, yo + 190), (1250, yo + 190)], STR, 2.4)
wire([(1350, yo + 175), (1390, yo + 175), (1390, yo + 370)], STR, 2.4)
wire([(690, yo + 395), (1330, yo + 395)], REF, 2.6); wire([(690, yo + 418), (1330, yo + 418)], ERR, 2.4)
add(f'<rect x="1000" y="{yo + 49}" width="90" height="22" fill="white" stroke="#555"/>'); text(1045, yo + 65, "◀ True ▶", 12, INK, "bold")
term(186, yo + 120, "Event Data", NUM)
const(372, yo + 77, 24, ",", STR); const(355, yo + 145, 40, "%.4f", STR)
wire([(395, yo + 88), (430, yo + 105)], STR, 1.6); wire([(395, yo + 156), (430, yo + 138)], STR, 1.6)
node(430, yo + 92, 150, 56, "Array To", "Spreadsheet String")
const(1020, yo + 77, 70, "TRIG,", STR)
glob(700, yo + 218, 190, "Sweep start", write=False)
text(795, yo + 266, "global read: t_start", 10.5, INK2)
node(700, yo + 293, 200, 54, "High Resolution", "Relative Seconds.vi: t_send", fill="#fde7d3", new=True)
node(960, yo + 240, 120, 64, "Format Into", "String", new=True)
const(950, yo + 312, 140, ";%.6f,%.6f", STR)
node(1250, yo + 145, 100, 62, "Concatenate", "3 inputs", new=True)
text(1355, yo + 168, "line", 12, STR, "bold", "start")
node(520, yo + 370, 170, 64, "TCP Open", "address, port, timeout ms")
node(1330, yo + 370, 120, 64, "TCP Write", "data: line")
text(1450, yo + 456, "then TCP Close, Clear Errors", 11, INK2, "normal", "end")
text(30, yo + 500, "Case selector: the RF-Soft-Trigger global. Errors are cleared, so an unreachable RF computer costs at most the 50 ms timeout.", 12.5, INK, "normal", "start")
text(30, yo + 520, "Line sent:  TRIG,&lt;event numbers&gt;(end of line);&lt;t_start&gt;,&lt;t_send&gt;", 12.5, INK, "bold", "start")
add('</svg>')

import sys
open(sys.argv[1], "w").write("\n".join(o))
