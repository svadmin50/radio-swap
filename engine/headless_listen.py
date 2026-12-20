import sys, os, json, threading, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import listen

out_dir = sys.argv[1]
log = os.path.join(out_dir, "listen_progress.txt")
stop = threading.Event()
t0 = time.time()

def post(kind, *a):
    with open(log, "a", encoding="utf-8") as f:
        f.write("%6.0fs %s %s\n" % (time.time() - t0, kind, " ".join(map(str, a))))

def watchdog():
    # hard stop after 20 min, or if a STOP file appears
    while not stop.is_set():
        if time.time() - t0 > 20 * 60 or os.path.exists(os.path.join(out_dir, "STOP")):
            post("log", "watchdog stop"); stop.set()
        time.sleep(2)

open(log, "w").close()
threading.Thread(target=watchdog, daemon=True).start()
try:
    k, groups = listen.Listener(918, post, stop).run()
    post("RESULT", k)
    json.dump({"k": k, "groups": groups}, open(os.path.join(out_dir, "listen_result.json"), "w"))
except Exception as e:
    post("ERROR", e)
stop.set()
