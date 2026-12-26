import json, os, threading, time
_lock = threading.Lock()
def _dir():
    base = os.environ.get("ProgramData", r"C:\ProgramData") if os.name == "nt" else "/tmp"
    return os.path.join(base, "AttentionTimeOS", "logs")
def log_event(component, ev, **fields):
    try:
        d = _dir(); os.makedirs(d, exist_ok=True)
        path = os.path.join(d, f"{component}.log")
        line = json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "mono": time.monotonic(), "pid": os.getpid(), "ev": ev, **fields}) + "\n"
        with _lock:
            try:
                if os.path.getsize(path) > 2*1024*1024: os.replace(path, path + ".1")
            except OSError: pass
            with open(path, "a", encoding="utf-8") as f: f.write(line)
    except Exception: pass
