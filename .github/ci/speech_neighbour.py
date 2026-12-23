"""How much slower other work on the same core gets while whisper-server makes a text, by model, threads and nice."""
import json
import os
import re
import socket
import statistics
import subprocess
import sys
import threading
import time
import urllib.request
import uuid

server, clip, *models = sys.argv[1:]
cpus = open("/sys/devices/system/cpu/cpu0/topology/thread_siblings_list").read().strip()
WORK = """
import sys, time, json
def piece():
    x = 0
    for i in range(N): x += i * i % 7
    return x
N = 20000
s = time.perf_counter(); piece(); N = int(N * 0.010 / (time.perf_counter() - s))
for _ in range(20): piece()
s = time.perf_counter(); piece(); N = int(N * 0.010 / (time.perf_counter() - s))
N = int(sys.argv[1]) or N
print(N, flush=True)
while True:
    due = time.perf_counter() + 0.05
    s = time.perf_counter(); piece()
    print("%.2f" % ((time.perf_counter() - s) * 1000), flush=True)
    time.sleep(max(0, due - time.perf_counter()))
"""


def ask(port, language):
    mark = uuid.uuid4().hex
    fields = {"response_format": "verbose_json", "language": language, "temperature": "0.0", "max_context": "0"}
    body = b"".join(f'--{mark}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                    for k, v in fields.items())
    body += (f'--{mark}\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n'
             "Content-Type: audio/wav\r\n\r\n").encode() + open(clip, "rb").read() + f"\r\n--{mark}--\r\n".encode()
    request = urllib.request.Request(f"http://127.0.0.1:{port}/inference", body,
                                     {"Content-Type": f"multipart/form-data; boundary={mark}"})
    with urllib.request.urlopen(request, timeout=900) as answer:
        json.load(answer)


class Neighbours:
    """Two processes, like the app server's two workers: each does a 10 ms piece of work twenty times a second."""

    def __init__(self, size=0):
        self.times = [[], []]
        self.size = size
        self.running = []
        for index in (0, 1):
            process = subprocess.Popen(["taskset", "-c", cpus, sys.executable, "-c", WORK, str(self.size)],
                                       stdout=subprocess.PIPE, text=True)
            self.size = self.size or int(process.stdout.readline())
            if size:
                process.stdout.readline()
            elif index:
                process.stdout.readline()
            threading.Thread(target=self.read, args=(process, index), daemon=True).start()
            self.running.append(process)

    def read(self, process, index):
        for line in process.stdout:
            self.times[index].append(float(line))

    def take(self):
        values = sorted(self.times[0] + self.times[1])
        self.times[0].clear()
        self.times[1].clear()
        return {"pieces": len(values), "median_ms": round(statistics.median(values), 1),
                "p95_ms": round(values[int(len(values) * 0.95)], 1), "longest_ms": round(values[-1], 1)}

    def stop(self):
        for process in self.running:
            process.kill()


neighbours = Neighbours()
time.sleep(1)
neighbours.take()
time.sleep(10)
print("RESULT " + json.dumps({"model": "none", "beside": neighbours.take()}), flush=True)
for model in models:
    for threads, nice, language in ((2, 0, "auto"), (2, 0, "en"), (1, 0, "en"), (2, 19, "en"), (1, 19, "en")):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        log = open("server.log", "w")
        process = subprocess.Popen(["nice", "-n", str(nice), "taskset", "-c", cpus, server, "-m", model, "--host",
                                    "127.0.0.1", "--port", str(port), "-t", str(threads), "-nlp"], stdout=log, stderr=log)
        try:
            for _ in range(600):
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2)
                    break
                except OSError:
                    time.sleep(0.2)
            time.sleep(1)
            neighbours.take()
            begun, took = time.time(), []
            while time.time() - begun < 12:
                start = time.time()
                ask(port, language)
                took.append(time.time() - start)
            beside = neighbours.take()
        finally:
            process.terminate()
            process.wait()
        print("RESULT " + json.dumps({"model": os.path.basename(model), "threads": threads, "nice": nice,
                                      "language": language, "took_s": round(statistics.median(took), 1),
                                      "beside": beside}), flush=True)
neighbours.stop()
