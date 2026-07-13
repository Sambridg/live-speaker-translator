from __future__ import annotations

import base64
import getpass
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from tkinter.scrolledtext import ScrolledText

import numpy as np
import soundcard as sc
import websocket


SAMPLE_RATE = 24_000
FRAME_MS = 200
BLOCK_FRAMES = SAMPLE_RATE * FRAME_MS // 1000
TRANSLATION_MODEL = "gpt-realtime-translate"
TRANSCRIPTION_MODEL = "gpt-realtime-whisper"
REALTIME_URL = (
    "wss://api.openai.com/v1/realtime/translations"
    f"?model={TRANSLATION_MODEL}"
)
TARGET_LANGUAGES = {
    "English": "en",
    "Spanish": "es",
    "Portuguese": "pt",
    "French": "fr",
    "Japanese": "ja",
    "Russian": "ru",
    "Chinese": "zh",
    "German": "de",
    "Korean": "ko",
    "Hindi": "hi",
    "Indonesian": "id",
    "Vietnamese": "vi",
    "Italian": "it",
}
APP_DIR = Path(__file__).resolve().parent
LOCAL_SETTINGS_FILE = APP_DIR / "settings.local.json"


class StreamFailure(RuntimeError):
    pass


class AudioSource:
    def __init__(self, label: str, device: object) -> None:
        self.label = label
        self.device = device


def _read_bws_token(path: Path) -> str:
    raw = path.read_text(encoding="utf-8").strip()
    for line in raw.splitlines():
        if line.lstrip().startswith("BWS_ACCESS_TOKEN="):
            return line.split("=", 1)[1].strip().strip("\"'")
    return raw


def _local_settings() -> dict[str, str]:
    if not LOCAL_SETTINGS_FILE.is_file():
        return {}
    try:
        data = json.loads(LOCAL_SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): str(value) for key, value in data.items() if value is not None}


def _setting(name: str, settings: dict[str, str], default: str = "") -> str:
    return os.getenv(name, "").strip() or settings.get(name, "").strip() or default


def load_bitwarden_openai_key() -> str:
    """Load an OpenAI key through an optional Bitwarden Secrets Manager bootstrap."""
    settings = _local_settings()
    bws_exe_text = _setting("LIVE_TRANSLATOR_BWS_EXE", settings)
    token_file_text = _setting("LIVE_TRANSLATOR_BWS_TOKEN_FILE", settings)
    project_file_text = _setting("LIVE_TRANSLATOR_BWS_PROJECT_FILE", settings)
    project_id = _setting("LIVE_TRANSLATOR_BWS_PROJECT_ID", settings)
    secret_key = _setting(
        "LIVE_TRANSLATOR_BWS_SECRET_KEY", settings, "OPENAI_API_KEY"
    )
    if not bws_exe_text or not token_file_text:
        raise RuntimeError("Bitwarden Secrets Manager is not configured")

    bws_exe = Path(bws_exe_text)
    token_file = Path(token_file_text)
    if not bws_exe.is_file():
        raise RuntimeError("The configured bws executable was not found")
    if not token_file.is_file():
        raise RuntimeError("The configured BWS token file was not found")
    if not project_id and project_file_text:
        project_file = Path(project_file_text)
        if project_file.is_file():
            project_id = project_file.read_text(encoding="utf-8").strip()

    token = _read_bws_token(token_file)
    if not token or not project_id:
        raise RuntimeError("The Bitwarden Secrets Manager bootstrap is incomplete")

    child_env = os.environ.copy()
    child_env["BWS_ACCESS_TOKEN"] = token
    creation_flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    result = subprocess.run(
        [str(bws_exe), "secret", "list", project_id, "--output", "json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=child_env,
        creationflags=creation_flags,
        timeout=20,
        check=False,
    )
    token = ""
    child_env.pop("BWS_ACCESS_TOKEN", None)
    if result.returncode != 0:
        raise RuntimeError(f"Bitwarden Secrets Manager lookup failed ({result.returncode})")
    try:
        items = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Bitwarden Secrets Manager returned invalid data") from exc
    matches = [item for item in items if item.get("key") == secret_key]
    if len(matches) != 1 or not str(matches[0].get("value", "")).strip():
        raise RuntimeError(f"The configured BWS secret {secret_key!r} is missing or ambiguous")
    return str(matches[0]["value"]).strip()


def resolve_openai_key() -> tuple[str, str]:
    existing = os.getenv("OPENAI_API_KEY", "").strip()
    if existing:
        return existing, "Credential loaded from the environment"
    try:
        return load_bitwarden_openai_key(), "Credential loaded from Bitwarden Secrets Manager"
    except Exception as exc:
        return "", f"Credential not loaded: {exc}"


def safety_identifier() -> str:
    local_identity = f"{getpass.getuser()}@{platform.node()}".encode("utf-8")
    return "live-audio-translator-" + hashlib.sha256(local_identity).hexdigest()[:24]


def pcm16_base64(samples: np.ndarray) -> str:
    audio = np.asarray(samples, dtype=np.float32)
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype("<i2")
    return base64.b64encode(pcm.tobytes()).decode("ascii")


class RealtimeTranslationConnection:
    def __init__(
        self,
        api_key: str,
        target_language: str,
        source_delta,
        translation_delta,
        status,
        failure,
    ) -> None:
        self.api_key = api_key
        self.target_language = target_language
        self.source_delta = source_delta
        self.translation_delta = translation_delta
        self.status = status
        self.failure = failure

        self.ready = threading.Event()
        self.failed = threading.Event()
        self.socket_open = threading.Event()
        self.session_closed = threading.Event()
        self.network_closed = threading.Event()
        self.closing = threading.Event()
        self._send_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._ws: websocket.WebSocketApp | None = None

    def start(self) -> None:
        self._ws = websocket.WebSocketApp(
            REALTIME_URL,
            header=[
                f"Authorization: Bearer {self.api_key}",
                f"OpenAI-Safety-Identifier: {safety_identifier()}",
            ],
            on_open=self._on_open,
            on_message=self._on_message,
            on_error=self._on_error,
            on_close=self._on_close,
        )
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        assert self._ws is not None
        self._ws.run_forever(ping_interval=20, ping_timeout=10)

    def _on_open(self, ws) -> None:
        self.socket_open.set()
        self.status("Connected; configuring quality models…")
        self._send(
            {
                "type": "session.update",
                "session": {
                    "audio": {
                        "input": {
                            "transcription": {
                                "model": TRANSCRIPTION_MODEL,
                            }
                        },
                        "output": {"language": self.target_language},
                    }
                },
            }
        )

    def _on_message(self, ws, raw: str) -> None:
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            self._fail("Realtime service returned an unreadable event")
            return

        event_type = event.get("type", "")
        if event_type == "session.created":
            self.status("Realtime interpreter connected…")
        elif event_type == "session.updated":
            self.ready.set()
            self.status("Streaming continuously • quality mode")
        elif event_type == "session.input_transcript.delta":
            self.source_delta(str(event.get("delta", "")))
        elif event_type == "session.output_transcript.delta":
            self.translation_delta(str(event.get("delta", "")))
        elif event_type == "session.output_audio.delta":
            # Deliberately ignored: this app shows text and never touches playback.
            return
        elif event_type == "session.closed":
            self.session_closed.set()
            self.status("Translation stream closed")
        elif event_type == "error":
            error = event.get("error") or {}
            message = str(error.get("message") or "Unknown Realtime API error")
            self._fail(message)

    def _on_error(self, ws, error) -> None:
        if not self.closing.is_set():
            self._fail(f"Realtime connection failed: {error}")

    def _on_close(self, ws, status_code, message) -> None:
        self.network_closed.set()
        if not self.closing.is_set() and not self.session_closed.is_set():
            code = status_code if status_code is not None else "no status"
            self._fail(f"Realtime connection closed unexpectedly ({code})")

    def _fail(self, detail: str) -> None:
        if self.failed.is_set():
            return
        self.failed.set()
        self.failure(detail)

    def _send(self, event: dict) -> None:
        if self._ws is None:
            raise StreamFailure("Realtime socket is not initialized")
        with self._send_lock:
            self._ws.send(json.dumps(event, separators=(",", ":")))

    def send_audio(self, samples: np.ndarray) -> None:
        if self.failed.is_set():
            raise StreamFailure("Realtime translation connection failed")
        if not self.ready.is_set():
            raise StreamFailure("Realtime translation session is not ready")
        self._send(
            {
                "type": "session.input_audio_buffer.append",
                "audio": pcm16_base64(samples),
            }
        )

    def finish(self) -> None:
        self.closing.set()
        if self.socket_open.is_set() and not self.session_closed.is_set():
            try:
                self._send({"type": "session.close"})
                self.session_closed.wait(timeout=12)
            except Exception:
                pass
        self.abort()

    def abort(self) -> None:
        self.closing.set()
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass


class TranslatorApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Live Speaker Translator")
        self.root.geometry("920x720")
        self.root.minsize(720, 560)

        self.sources: list[AudioSource] = []
        self.stop_event = threading.Event()
        self.capture_thread: threading.Thread | None = None
        self.session: RealtimeTranslationConnection | None = None
        self.error_shown = False

        initial_key, key_status = resolve_openai_key()
        self.source_var = tk.StringVar()
        self.target_language_var = tk.StringVar(value="English")
        self.key_var = tk.StringVar(value=initial_key)
        self.status_var = tk.StringVar(value=key_status)
        self.level_var = tk.DoubleVar(value=0)

        self._build_ui()
        self.refresh_sources()
        self.root.protocol("WM_DELETE_WINDOW", self.close)

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=16)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(1, weight=1)
        outer.rowconfigure(7, weight=1)

        ttk.Label(
            outer,
            text="Live Speaker Translator",
            font=("Segoe UI", 18, "bold"),
        ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 4))
        ttk.Label(
            outer,
            text="Streams speaker audio continuously, shows what was heard, and translates it into your chosen language live.",
        ).grid(row=1, column=0, columnspan=3, sticky="w", pady=(0, 14))

        ttk.Label(outer, text="Speaker source").grid(
            row=2, column=0, sticky="w", padx=(0, 10)
        )
        self.source_box = ttk.Combobox(
            outer, textvariable=self.source_var, state="readonly"
        )
        self.source_box.grid(row=2, column=1, sticky="ew")
        ttk.Button(outer, text="Refresh", command=self.refresh_sources).grid(
            row=2, column=2, padx=(8, 0)
        )

        ttk.Label(outer, text="OpenAI API key").grid(
            row=3, column=0, sticky="w", padx=(0, 10), pady=(10, 0)
        )
        self.key_entry = ttk.Entry(outer, textvariable=self.key_var, show="•")
        self.key_entry.grid(
            row=3, column=1, columnspan=2, sticky="ew", pady=(10, 0)
        )

        ttk.Label(outer, text="Lower pane language").grid(
            row=4, column=0, sticky="w", padx=(0, 10), pady=(10, 0)
        )
        self.target_box = ttk.Combobox(
            outer,
            textvariable=self.target_language_var,
            values=list(TARGET_LANGUAGES),
            state="readonly",
        )
        self.target_box.grid(
            row=4, column=1, columnspan=2, sticky="ew", pady=(10, 0)
        )
        self.target_box.bind("<<ComboboxSelected>>", self._target_changed)

        ttk.Label(outer, text="Quality pipeline").grid(
            row=5, column=0, sticky="w", padx=(0, 10), pady=(10, 0)
        )
        ttk.Label(
            outer,
            text=(
                "gpt-realtime-whisper (live source captions)  →  "
                "gpt-realtime-translate (selected language)"
            ),
            font=("Segoe UI", 9, "bold"),
        ).grid(row=5, column=1, columnspan=2, sticky="w", pady=(10, 0))

        controls = ttk.Frame(outer)
        controls.grid(row=6, column=0, columnspan=3, sticky="ew", pady=14)
        self.start_button = ttk.Button(
            controls, text="Start live translation", command=self.start
        )
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(
            controls, text="Stop", command=self.stop, state="disabled"
        )
        self.stop_button.pack(side="left", padx=8)
        ttk.Button(controls, text="Clear", command=self.clear).pack(side="left")
        ttk.Label(controls, text="Input").pack(side="left", padx=(18, 5))
        ttk.Progressbar(
            controls, maximum=0.05, variable=self.level_var, length=100
        ).pack(side="left")
        ttk.Label(controls, textvariable=self.status_var).pack(side="right")

        panes = ttk.Panedwindow(outer, orient="vertical")
        panes.grid(row=7, column=0, columnspan=3, sticky="nsew")

        source_frame = ttk.Labelframe(panes, text="Source transcript • what the model heard")
        self.target_frame = ttk.Labelframe(panes, text="English translation • live")
        panes.add(source_frame, weight=1)
        panes.add(self.target_frame, weight=1)

        self.source_text = ScrolledText(
            source_frame, wrap="word", font=("Segoe UI", 11), padx=10, pady=8
        )
        self.source_text.pack(fill="both", expand=True, padx=6, pady=6)
        self.translation_text = ScrolledText(
            self.target_frame, wrap="word", font=("Segoe UI", 13), padx=10, pady=8
        )
        self.translation_text.pack(fill="both", expand=True, padx=6, pady=6)

        ttk.Label(
            outer,
            text=(
                "Passive loopback leaves speaker playback unchanged. Audio streams to OpenAI only while active; "
                "Realtime translation is billed by audio duration."
            ),
            foreground="#555555",
        ).grid(row=8, column=0, columnspan=3, sticky="w", pady=(10, 0))

    def refresh_sources(self) -> None:
        if self.capture_thread and self.capture_thread.is_alive():
            return
        found: list[AudioSource] = []
        seen: set[str] = set()
        default_name = ""
        try:
            try:
                default_speaker = sc.default_speaker()
                default_name = str(default_speaker.name)
                loopback = sc.get_microphone(default_name, include_loopback=True)
                label = f"{default_name} [speaker loopback — recommended]"
                found.append(AudioSource(label, loopback))
                seen.add(default_name)
            except Exception:
                pass
            for speaker in sc.all_speakers():
                name = str(speaker.name)
                if name in seen:
                    continue
                try:
                    loopback = sc.get_microphone(name, include_loopback=True)
                except Exception:
                    continue
                found.append(AudioSource(f"{name} [speaker loopback]", loopback))
                seen.add(name)
            for mic in sc.all_microphones(include_loopback=False):
                label = f"{mic.name} [microphone]"
                if label not in seen:
                    found.append(AudioSource(label, mic))
                    seen.add(label)
        except Exception as exc:
            messagebox.showerror("Audio error", f"Could not list audio devices.\n\n{exc}")
            return

        self.sources = found
        labels = [source.label for source in found]
        self.source_box["values"] = labels
        if labels:
            current = self.source_var.get()
            self.source_var.set(current if current in labels else labels[0])
        else:
            self.source_var.set("")
            self.status_var.set("No audio sources found")

    def start(self) -> None:
        source = next(
            (item for item in self.sources if item.label == self.source_var.get()),
            None,
        )
        if source is None:
            messagebox.showwarning("No audio source", "Select a speaker source first.")
            return
        api_key = self.key_var.get().strip()
        if not api_key:
            messagebox.showwarning(
                "API key required",
                "Enter an OpenAI API key, set OPENAI_API_KEY, or configure Bitwarden Secrets Manager.",
            )
            return
        target_name = self.target_language_var.get()
        target_code = TARGET_LANGUAGES.get(target_name)
        if target_code is None:
            messagebox.showwarning("Target language", "Choose a supported target language.")
            return

        self.stop_event.clear()
        self.error_shown = False
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.source_box.configure(state="disabled")
        self.target_box.configure(state="disabled")
        self.key_entry.configure(state="disabled")
        self.status_var.set("Connecting to Realtime Translation…")

        stamp = time.strftime("%H:%M:%S")
        self._append_source(f"\n\n— Session started {stamp} —\n")
        self.target_frame.configure(text=f"{target_name} translation • live")
        self._append_translation(
            f"\n\n— {target_name} translation started {stamp} —\n"
        )

        self.session = RealtimeTranslationConnection(
            api_key=api_key,
            target_language=target_code,
            source_delta=lambda delta: self._ui(self._append_source, delta),
            translation_delta=lambda delta: self._ui(self._append_translation, delta),
            status=lambda status: self._ui(self.status_var.set, status),
            failure=self._stream_failure,
        )
        self.session.start()
        self.capture_thread = threading.Thread(
            target=self._capture_loop, args=(source,), daemon=True
        )
        self.capture_thread.start()

    def _capture_loop(self, source: AudioSource) -> None:
        assert self.session is not None
        session = self.session
        try:
            deadline = time.monotonic() + 18
            while not session.ready.is_set():
                if session.failed.is_set():
                    raise StreamFailure("Realtime translation session could not start")
                if self.stop_event.is_set():
                    return
                if time.monotonic() >= deadline:
                    raise StreamFailure("Timed out while opening Realtime Translation")
                time.sleep(0.05)

            with source.device.recorder(
                samplerate=SAMPLE_RATE,
                channels=1,
                blocksize=BLOCK_FRAMES,
            ) as recorder:
                self._ui(self.status_var.set, "Streaming continuously • quality mode")
                while not self.stop_event.is_set():
                    block = np.asarray(
                        recorder.record(numframes=BLOCK_FRAMES), dtype=np.float32
                    ).reshape(-1)
                    rms = float(np.sqrt(np.mean(np.square(block))))
                    self._ui(self.level_var.set, min(rms, 0.05))
                    session.send_audio(block)
        except Exception as exc:
            if not self.stop_event.is_set():
                self._stream_failure(str(exc))
        finally:
            self._ui(self.status_var.set, "Flushing final translation…")
            session.finish()
            self._ui(self._reset_controls)

    def _stream_failure(self, detail: str) -> None:
        self.stop_event.set()
        self._ui(self._append_translation, f"\n\n[Stream error] {detail}\n")
        if not self.error_shown:
            self.error_shown = True
            self._ui(messagebox.showerror, "Translation stream error", detail)

    def stop(self) -> None:
        self.stop_event.set()
        self.status_var.set("Flushing final translation…")
        self.stop_button.configure(state="disabled")

    def clear(self) -> None:
        self.source_text.delete("1.0", "end")
        self.translation_text.delete("1.0", "end")

    def _target_changed(self, _event=None) -> None:
        target_name = self.target_language_var.get()
        self.target_frame.configure(text=f"{target_name} translation • live")

    def _append_source(self, text: str) -> None:
        self.source_text.insert("end", text)
        self.source_text.see("end")

    def _append_translation(self, text: str) -> None:
        self.translation_text.insert("end", text)
        self.translation_text.see("end")

    def _reset_controls(self) -> None:
        self.level_var.set(0)
        self.status_var.set("Stopped")
        self.start_button.configure(state="normal")
        self.stop_button.configure(state="disabled")
        self.source_box.configure(state="readonly")
        self.target_box.configure(state="readonly")
        self.key_entry.configure(state="normal")

    def _ui(self, callback, *args) -> None:
        try:
            self.root.after(0, callback, *args)
        except RuntimeError:
            pass

    def close(self) -> None:
        self.stop_event.set()
        if self.session is not None:
            self.session.abort()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    TranslatorApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
