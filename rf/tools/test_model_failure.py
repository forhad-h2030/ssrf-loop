#!/usr/bin/env python3
"""A failing model must switch RF off and stop the server; bad events must not. Dry run; the real server must be off.
    python tools/test_model_failure.py
"""
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

RF = Path(__file__).resolve().parent.parent
MODEL = RF.parent / "model" / "power_model.pth"
PORT = 11111


def server(model):
    """Dry-run server, AI mode: (process, output lines)."""
    p = subprocess.Popen([sys.executable, "-u", str(RF / "tcp_run_power_profile.py"), "--dry-run", "--absolute",
                          "--max-dbm", "1", "--fixed-cw", "1", "--mode", "model", "--model", str(model),
                          "--stop-on-stdin-close"], cwd=RF, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True)
    assert p.stdin is not None and p.stdout is not None
    out = []
    threading.Thread(target=lambda: [out.append(line.rstrip()) for line in p.stdout], daemon=True).start()
    t_end = time.time() + 30
    while time.time() < t_end and not any("waiting on port" in line for line in out) and p.poll() is None:
        time.sleep(0.1)
    return p, out


def event(k, points=None, count: float = 401):
    """One TRIG,<event> line as SaveData.vi sends it."""
    head = [3.6e4, 50000.0, 32.68, 0.002, count, k] + [0.0] * 6 + [0.8] + [0.0] * 12
    pts = points if points is not None else [0.3 + 0.001 * i for i in range(401)]
    return "TRIG," + ",".join(str(v) for v in head + pts) + "\r\n"


def send(line):
    try:
        s = socket.create_connection(("127.0.0.1", PORT), timeout=2)
        s.sendall(line.encode())
        s.close()
    except OSError:
        return False
    time.sleep(0.5)
    return True


def stop(p):
    try:
        p.stdin.close()  # type: ignore[union-attr]
    except OSError:
        pass
    try:
        return p.wait(timeout=15)
    except subprocess.TimeoutExpired:
        p.kill()
        return None


def check(name, ok, out):
    print(("PASS  " if ok else "FAIL  ") + name)
    if not ok:
        print("      server said:\n      " + "\n      ".join(out[-12:]))
    return ok


def main():
    if not MODEL.is_file():
        sys.exit(f"{MODEL} is not here: copy the model there first")
    results = []

    # 1. bad events: refused, server keeps serving
    p, out = server(MODEL)
    send(event(1))
    send(event(2, count=float("nan")))
    send(event(3, points=[float("nan")] * 401))
    send(event(4))
    played = [line for line in out if "DRIVEN event" in line]
    results.append(check("bad events refused, RF unchanged, server still serving",
                         len(played) == 2 and "updated in place" in played[-1] and p.poll() is None
                         and not any("MODEL FAILED" in line for line in out), out))
    stop(p)

    # 2. NaN profile: RF off, exit code 3
    p, out = server(MODEL)
    send(event(1))
    assert p.stdin is not None
    p.stdin.write('{"test": "nan_profile"}\n')
    p.stdin.flush()
    time.sleep(0.3)
    send(event(2))
    send(event(3))
    try:
        code = p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        code = None
    played = [line for line in out if "DRIVEN event" in line]
    results.append(check("NaN profile: MODEL FAILED, RF off, server stopped (exit code 3), nothing driven after",
                         code == 3 and any("MODEL FAILED: event 2" in line for line in out)
                         and any(line.startswith("RF off") for line in out) and len(played) == 1, out))
    stop(p)

    # 3. unloadable model: exit code 3
    with tempfile.TemporaryDirectory() as d:
        broken = Path(d) / "broken.pth"
        broken.write_bytes(b"not a model")
        p, out = server(broken)
        code = stop(p)
    results.append(check("broken model file: MODEL FAILED at start (exit code 3)",
                         code == 3 and any("MODEL FAILED: cannot load" in line for line in out), out))

    print(f"\n{sum(results)} of {len(results)} passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
