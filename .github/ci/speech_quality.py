"""Word error rate of whisper-server on public recordings with their texts (FLEURS, CC-BY 4.0), by model and window."""
import json
import os
import re
import socket
import subprocess
import sys
import tarfile
import time
import unicodedata
import urllib.request
import uuid
import wave

server, ffmpeg, model, count = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
BASE = "https://huggingface.co/datasets/google/fleurs/resolve/main/data"


def words(text):
    text = unicodedata.normalize("NFKC", text).lower().replace("’", "'").replace("ʼ", "'")
    return re.sub(r"[^\w' ]+", " ", text).split()


def distance(a, b):
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        before, row[0] = row[0], i
        for j, y in enumerate(b, 1):
            before, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, before + (x != y))
    return row[-1]


def clips(language):
    table = urllib.request.urlopen(f"{BASE}/{language}/dev.tsv", timeout=60).read().decode()
    texts = {line.split("\t")[1]: line.split("\t")[2] for line in table.splitlines() if line.count("\t") >= 3}
    found, seen = [], set()
    with urllib.request.urlopen(f"{BASE}/{language}/audio/dev.tar.gz", timeout=120) as stream, \
            tarfile.open(fileobj=stream, mode="r|gz") as archive:
        for member in archive:
            name = os.path.basename(member.name)
            if member.isfile() and name in texts and texts[name] not in seen:
                seen.add(texts[name])
                with open("in.wav", "wb") as out:
                    out.write(archive.extractfile(member).read())
                target = f"{language}-{len(found)}.wav"
                subprocess.run([ffmpeg, "-loglevel", "error", "-y", "-i", "in.wav", "-ar", "16000", "-ac", "1",
                                "-c:a", "pcm_s16le", target], check=True)
                with wave.open(target) as w:
                    found.append((target, w.getnframes() / w.getframerate(), texts[name]))
            if len(found) == count:
                return found
    return found


def ask(port, path, language):
    mark = uuid.uuid4().hex
    fields = {"response_format": "verbose_json", "language": language, "temperature": "0.0", "temperature_inc": "0.2",
              "entropy_thold": "2.4", "logprob_thold": "-1.0", "max_context": "0"}
    body = b"".join(f'--{mark}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                    for k, v in fields.items())
    body += (f'--{mark}\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n'
             "Content-Type: audio/wav\r\n\r\n").encode() + open(path, "rb").read() + f"\r\n--{mark}--\r\n".encode()
    request = urllib.request.Request(f"http://127.0.0.1:{port}/inference", body,
                                     {"Content-Type": f"multipart/form-data; boundary={mark}"})
    with urllib.request.urlopen(request, timeout=900) as answer:
        return json.load(answer)


def start(context):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    log = open("server.log", "w")
    process = subprocess.Popen([server, "-m", model, "--host", "127.0.0.1", "--port", str(port), "-t", "4", "-nlp",
                                "-ac", str(context)], stdout=log, stderr=log)
    for _ in range(600):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2)
            return process, port
        except OSError:
            time.sleep(0.2)
    raise SystemExit("not ready")


for language in ("en_us", "uk_ua", "de_de"):
    recordings = clips(language)
    longest = max(seconds for _, seconds, _ in recordings)
    for window, context in (("full", 0), ("short", min(1500, int(longest * 50) + 128))):
        for told in ("auto", language[:2]):
            process, port = start(context)
            wrong = total = 0
            heard, worst = [], (0.0, "", "")
            try:
                for path, _, text in recordings:
                    answer = ask(port, path, told)
                    want, got = words(text), words(answer["text"])
                    errors = distance(want, got)
                    wrong, total = wrong + errors, total + len(want)
                    heard.append(answer.get("language"))
                    if errors / len(want) >= worst[0]:
                        worst = (errors / len(want), text, " ".join(answer["text"].split()))
            finally:
                process.terminate()
                process.wait()
            print("RESULT " + json.dumps({
                "model": os.path.basename(model), "language": language, "told": told, "window": window,
                "clips": len(recordings), "longest_s": round(longest, 1), "words": total,
                "wer_percent": round(100 * wrong / total, 1), "heard": sorted(set(map(str, heard))),
                "worst": worst}, ensure_ascii=False), flush=True)
