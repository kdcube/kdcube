"""How long whisper-server needs for a short recording on one processor core, by model, language and window."""
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
import uuid
import wave

server, model, *clips = sys.argv[1:]
cpus = open("/sys/devices/system/cpu/cpu0/topology/thread_siblings_list").read().strip()


def post(url, path, language):
    mark = uuid.uuid4().hex
    fields = {"response_format": "verbose_json", "language": language, "temperature": "0.0", "temperature_inc": "0.2",
              "entropy_thold": "2.4", "logprob_thold": "-1.0", "max_context": "0"}
    body = b"".join(f'--{mark}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                    for k, v in fields.items())
    body += (f'--{mark}\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n'
             "Content-Type: audio/wav\r\n\r\n").encode() + open(path, "rb").read() + f"\r\n--{mark}--\r\n".encode()
    request = urllib.request.Request(url, body, {"Content-Type": f"multipart/form-data; boundary={mark}"})
    with urllib.request.urlopen(request, timeout=900) as answer:
        return json.load(answer)


def run(clip, language, window, threads):
    with wave.open(clip) as w:
        seconds = w.getnframes() / w.getframerate()
    context = 0 if window == "full" else min(1500, int(seconds * 50) + 128)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    held = cpus if threads == 2 else cpus.replace("-", ",").split(",")[0]
    log = open("server.log", "w")
    process = subprocess.Popen(["taskset", "-c", held, server, "-m", model, "--host", "127.0.0.1", "--port", str(port),
                                "-t", str(threads), "-nlp", "-ac", str(context)], stdout=log, stderr=log)
    try:
        for _ in range(600):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2)
                break
            except OSError:
                time.sleep(0.2)
        start = time.time()
        text = " ".join(post(f"http://127.0.0.1:{port}/inference", clip, language)["text"].split())
        took = time.time() - start
        peak = int(re.search(r"VmHWM:\s+(\d+)", open(f"/proc/{process.pid}/status").read()).group(1)) // 1024
    finally:
        process.terminate()
        process.wait()
    encodes = re.findall(r"encode time =\s+([\d.]+) ms /\s+(\d+) runs", open("server.log").read())
    print("RESULT " + json.dumps({"model": os.path.basename(model), "clip_s": round(seconds), "language": language,
                                  "window": window, "threads": threads, "took_s": round(took, 1), "peak_mb": peak,
                                  "encodes": encodes[-1:] , "text": text}), flush=True)


for clip in clips:
    for language, window, threads in (("auto", "full", 2), ("en", "full", 2), ("auto", "short", 2),
                                      ("en", "short", 2), ("en", "full", 1), ("en", "short", 1)):
        run(clip, language, window, threads)
