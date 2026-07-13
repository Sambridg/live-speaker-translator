# Live Speaker Translator

A Windows desktop app that passively captures the computer's speaker stream, transcribes the source language, and continuously translates it into a language you choose.

The original speaker output keeps playing normally. The app listens to a passive Windows loopback copy and displays source captions plus a translated text stream.

## Setup

1. Install Python 3.11 or newer from [python.org](https://www.python.org/downloads/windows/). During setup, enable **Add Python to PATH**.
2. Double-click `install.cmd` once.
3. Double-click `start.cmd`.
4. Paste an OpenAI API key into the app or set the `OPENAI_API_KEY` environment variable before launching it.
5. Keep the recommended **speaker loopback** source selected.
6. Choose the language for the lower translation pane.
7. Click **Start live translation**.

## How it behaves

- The app streams exact 200 ms, 24 kHz PCM16 frames to OpenAI while active.
- `gpt-realtime-whisper` shows the live source-language text so you can compare what the system heard with what it translated.
- `gpt-realtime-translate` continuously produces the selected-language interpretation while source audio is still arriving.
- The two text panes show what the transcription model heard and what the interpretation model translated.
- The lower pane can target English, Spanish, Portuguese, French, Japanese, Russian, Chinese, German, Korean, Hindi, Indonesian, Vietnamese, or Italian.
- Speaker loopback is passive. It records a copy of the Windows output stream without rerouting, muting, or changing playback.
- Translated audio returned by the model is deliberately discarded, so the application never plays over or alters the original sound.
- Click **Stop** before changing audio devices.

## Privacy and cost

While active, the speaker stream is sent to OpenAI's Realtime Translation API. A key pasted into the app is kept in process memory and is not saved. Realtime translation is billed by audio duration and is separate from a ChatGPT subscription. Your API account must have access to `gpt-realtime-translate`. Do not record people without any consent required by your local law or circumstances.

## Optional Bitwarden Secrets Manager setup

The app can load the API key through the Bitwarden Secrets Manager CLI without storing the key in this repository.

1. Copy `settings.local.example.json` to `settings.local.json`.
2. Set the paths to your `bws` executable, machine-access-token file, and project-ID file. Alternatively, provide `LIVE_TRANSLATOR_BWS_PROJECT_ID` directly.
3. Set `LIVE_TRANSLATOR_BWS_SECRET_KEY` to the secret name in your project. It defaults to `OPENAI_API_KEY`.

`settings.local.json` is ignored by Git. The same setting names can be supplied as environment variables instead of using a file.

## Troubleshooting

- If speaker loopback is silent, make sure the selected source is the speaker/headphone device currently playing sound, then click **Refresh**.
- Bluetooth headsets can expose several similarly named devices. Try the source matching the active Windows output.
- If the API reports an authentication or quota error, check the API key and billing status.

The app uses OpenAI's dedicated [`gpt-realtime-translate`](https://developers.openai.com/api/docs/models/gpt-realtime-translate) interpreter model with `gpt-realtime-whisper` source transcription.

## License

MIT
