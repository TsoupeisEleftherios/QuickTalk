# Third-party software in QuickTalk.exe

QuickTalk itself is MIT licensed (see LICENSE). The packaged app includes these projects,
each under its own license:

| Project | License |
|---|---|
| faster-whisper, CTranslate2 | MIT |
| OpenAI Whisper models (downloaded on first use) | MIT |
| ONNX Runtime (DirectML build), Silero VAD model (in faster-whisper) | MIT |
| DirectML (DirectML.dll, in the ONNX Runtime DirectML build) | Microsoft DirectML license (redistributable) |
| Whisper ONNX models from huggingface.co/Xenova (only on AMD / Intel cards, downloaded on first use) | MIT / Apache-2.0 |
| tkinterdnd2, tkdnd (drag and drop) | MIT / BSD-style |
| tokenizers, huggingface_hub | Apache-2.0 |
| PyAV / FFmpeg libraries | BSD-3-Clause / LGPL-2.1+ |
| NumPy | BSD-3-Clause |
| SentencePiece | Apache-2.0 |
| webrtcvad-wheels | MIT |
| pystray | LGPL-3.0 (used unmodified, replaceable in the `_internal` folder) |
| Pillow | MIT-CMU (HPND) |
| psutil | BSD-3-Clause |
| sv-ttk (Sun Valley theme) | MIT |
| proc-tap, PyAudioWPatch (PortAudio) | MIT |
| Python and Tcl/Tk | PSF License / Tcl license |
| Argos Translate models (only if you use offline translation) | MIT / CC |
| NVIDIA cuBLAS / cuDNN (only if you click Add GPU support, downloaded from pypi.org) | NVIDIA license |

The source of every project is available from its own homepage or PyPI page.
