# AnimePi Architecture

AnimePi keeps startup configuration in `animepi.config.json` and transactional runtime state in `.animepi.db` on the media drive. Legacy JSON state is imported once, backed up, and then treated as migration evidence.

The acquisition daemon organizes media and schedules lightweight work. The web process authenticates users, serves media, and enqueues persistent jobs. Dedicated workers execute administrative jobs, browser renditions, and subtitle synchronization. Media and subtitle workers share a host lock so only one CPU-heavy task runs at a time.

Original episode files are authoritative and immutable. Browser playback chooses a verified direct source, a stream-copy HLS rendition, or a disposable H.264/AAC HLS rendition. Cache eviction never removes originals.

Subtitle tracks are parsed into a canonical cue model. Japanese cues align against local Whisper timestamps and Silero voice activity; secondary tracks align against the Japanese timeline. Only high-confidence transforms apply automatically.

The Pi runtime pins `whisper.cpp` to commit `080bbbe85230f624f0b52127f1ae1218247989f9` and uses the multilingual `small-q5_1` model with Silero VAD 6.2.0.

The Anki add-on owns the managed note type and reports collection capabilities. The server validates target deck, model, and fields before leasing an outbox item to a paired desktop.
