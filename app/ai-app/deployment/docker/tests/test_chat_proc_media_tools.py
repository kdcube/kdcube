# SPDX-License-Identifier: MIT
"""Every chat-proc image ships ffmpeg in its production stage.

Bundles that take voice input (a recording from a browser, a Telegram voice
note, which is OGG/Opus) convert it to 16 kHz mono WAV before speech
recognition; whisper.cpp's server reads WAV only. The conversion runs in
chat-proc, so each chat-proc image installs ffmpeg from the OS packages. Every
Dockerfile_Chatproc is discovered here, so a new deployment cannot miss it.
"""
import re
from pathlib import Path

DEPLOYMENT_ROOT = Path(__file__).resolve().parents[2]
APT_INSTALL = re.compile(r"apt-get install(?:[^\n]*\\\n)*[^\n]*")  # the command with its continued lines


def _production_stage(text: str) -> str:
    starts = [match.start() for match in re.finditer(r"(?m)^FROM\s", text)]
    return text[starts[-1]:]


def _chat_proc_dockerfiles() -> list[Path]:
    return sorted(DEPLOYMENT_ROOT.rglob("Dockerfile_Chatproc"))


def test_every_chat_proc_image_is_found():
    found = {str(path.relative_to(DEPLOYMENT_ROOT)) for path in _chat_proc_dockerfiles()}
    assert {
        "docker/all_in_one_kdcube/Dockerfile_Chatproc",
        "docker/custom-ui-managed-infra/Dockerfile_Chatproc",
        "kubernetes/with-managed-infra/Dockerfile_Chatproc",
    } <= found


def test_every_chat_proc_production_stage_installs_ffmpeg():
    missing = []
    for path in _chat_proc_dockerfiles():
        installs = APT_INSTALL.findall(_production_stage(path.read_text(encoding="utf-8")))
        if not any(re.search(r"(?m)^\s*ffmpeg\s*\\?$", command) for command in installs):
            missing.append(str(path.relative_to(DEPLOYMENT_ROOT)))
    assert not missing, f"ffmpeg is not installed in the production stage of: {missing}"
