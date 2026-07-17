# AnimePi Architecture

AnimePi keeps startup configuration in `animepi.config.json` and transactional runtime state in `.animepi.db` on the media drive. Legacy JSON state is imported once, backed up, and then treated as migration evidence.

The acquisition daemon organizes media and schedules lightweight work. The web process authenticates users, serves media, and enqueues persistent jobs. Dedicated workers execute administrative jobs, browser renditions, and subtitle synchronization. Media and subtitle workers share a host lock so only one CPU-heavy task runs at a time.

Original episode files are authoritative and immutable. Browser playback chooses a verified direct source, a stream-copy HLS rendition, or a disposable H.264/AAC HLS rendition. Cache eviction never removes originals.

Subtitle synchronization is a resumable engine-v2 pipeline. A stable audio identity selects the Japanese stream, validates its detected language, caches standalone Silero VAD, and analyzes overlapping five-minute Whisper chunks. Japanese tracks align to Japanese ASR; English tracks align independently to Whisper's English translation of the same audio, so either language works without the other.

ASS/SSA/SRT/VTT tracks share one canonical cue model that retains source metadata while excluding drawings, karaoke fragments, duplicate layers, signs, songs, and SDH events from dialogue alignment. Preflight and lexical checks reject wrong-episode or wrong-language tracks instead of warping them. The aligner supports skipped cues and one-to-many or many-to-one segment matches, then selects offset, affine, or evidence-backed monotone piecewise timing. Only results meeting the strict confidence, anchor, coverage, median, and p95 gates become active; review and rejected results leave raw timing in place.

Playback timing has one precedence order: media timeline origin, engine transform, engine cue-boundary refinement, profile track correction, and rendition mapping. Manual nudges and anchors are revisioned and undoable. The player presents uninterrupted Watch mode and cue-pausing Study mode; Learning reports only observable Seen, Looked up, Mined, Reviewed, Known, and Ignored evidence.

The Pi runtime pins `whisper.cpp` to commit `080bbbe85230f624f0b52127f1ae1218247989f9` and uses the multilingual `small-q5_1` model with Silero VAD 6.2.0.

The Anki add-on owns the managed note type and reports collection capabilities. The server validates target deck, model, and fields before leasing an outbox item to a paired desktop.
