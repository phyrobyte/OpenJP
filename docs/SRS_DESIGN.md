# AnimePi SRS — design

Replaces the Anki bridge with a native scheduler built on **FSRS**, tuned for
immersion. The point of doing this ourselves is the thing Anki structurally
cannot do: **the scheduler knows what you watched and how you watched it.**

---

## 1. Why not Anki

Anki treats a card as an isolated stimulus. Every memory event that matters in
immersion happens outside it:

- you met the word 6 times in episodes since the last review
- you met it in 4 *different* shows, not the same sentence 4 times
- you heard it and read it simultaneously (subtitle + audio)
- you looked it up mid-episode (an explicit "I don't know this" signal)
- the word appears 40 times in the episode queued up next

Anki sees none of that, so it schedules against a forgetting curve that is
already wrong by the time the card comes due. We have all of this data
already — `word_stats` in [animepi_learning.py](../animepi_deploy/animepi_learning.py)
tracks `possible_encounters`, `modes`, `titles`, and the last 5 `contexts` per
word.

---

## 2. FSRS core (unchanged)

FSRS models memory as three variables — the **DSR** model, from Piotr Woźniak's
SuperMemo work via MaiMemo's DHP model:

| | meaning | range |
|---|---|---|
| **D** ifficulty | intrinsic hardness of the item | 1–10 |
| **S** tability | days until retrievability falls to 90% | days |
| **R** etrievability | probability of recall right now | 0–1 |

Forgetting curve (FSRS-5, power law — replaced the older exponential because it
fits long intervals better):

```
DECAY  = -0.5
FACTOR = 0.9^(1/DECAY) - 1        # = 19/81
R(t,S) = (1 + FACTOR * t/S)^DECAY
```

Stability after a successful review:

```
S' = S * (1 + e^w8 * (11 - D) * S^(-w9) * (e^((1-R) * w10) - 1) * hard * easy)
```

Three properties matter for our tuning, and all three are load-bearing:

1. `(11 - D)` — harder items gain stability more slowly
2. `S^(-w9)` — diminishing returns; stability saturates
3. `(e^((1-R)·w10) - 1)` — **gains are largest when R is low.** Reviewing
   something you nearly forgot is worth far more than reviewing something fresh.

19 parameters (FSRS-5) optimized per-user from review history. MIT licensed, so
we can vendor or `pip install fsrs` freely.

---

## 3. The immersion extensions ("special tuning")

Standard FSRS assumes the only memory events are explicit reviews. That
assumption is false here. Four extensions, each tied to a specific finding.

### 3.1 Passive exposure as a sub-threshold review

**Research:** incidental vocabulary acquisition from subtitled video is real and
dose-dependent — studies manipulating 2/4/6/8 exposures find monotonic gains —
but each encounter is far weaker than active retrieval.

**Model:** every subtitle encounter applies a small stability gain, shaped like
the FSRS recall term so it inherits the "worth more when nearly forgotten"
property:

```
S' = S * (1 + w_pe * (1 - R) * m_mode * c_novel * decay_within_session)
```

- `w_pe ≈ 0.05–0.15` — passive weight, roughly a tenth of a real review
- `m_mode` — **modality**: audio+subtitle `1.0`, subtitle only `0.7`,
  audio only `0.5`. Bimodal input measurably beats either channel alone.
- `c_novel` — `1.0`, or higher if this context is new (see 3.2)
- `decay_within_session = e^(-λ·n)` — the 12th time a word appears in one
  episode is not 12 reviews. Massed exposure has sharply diminishing returns.

Critically, a passive exposure **pushes the due date back** (recomputed from the
new S) rather than resetting it. Seeing a word in the wild is genuine evidence
you need testing less urgently.

### 3.2 Context variability bonus

**Research:** this is the strongest finding for our use case. Varied contexts
beat identical repetitions for retention, and — importantly — *the benefit is
larger when repetitions are spaced*. Variable retrieval is a "desirable
difficulty."

**Model:** at review time, scale the stability gain by context diversity:

```
ctx_factor = 1 + w_ctx * ln(1 + distinct_contexts)
```

`distinct_contexts` counts distinct (title, sentence) pairs. Meeting 食べる in
four different shows should be worth more than four hits in one episode — and
under plain FSRS it is worth exactly the same.

### 3.3 Lookup as a difficulty signal

A mid-episode dictionary lookup is an unambiguous "I did not know this" event,
which is exactly what D is supposed to capture. Repeated encounters *without*
lookup, after a prior lookup, are weak positive evidence.

```
lookup            → D += w_lookup
n encounters, no lookup, post-lookup → D -= w_fluent (small, capped)
```

### 3.4 Watch-aware scheduling

This is the part that justifies the whole project. Instead of "what is due
today," the question becomes **"what is due, and what is about to be watched?"**

- **Defer to immersion.** If a word is due soon *and* appears in the next queued
  episode, don't test it — let the episode be the review, then apply 3.1. Tests
  are for words immersion won't cover.
- **Pre-teach.** Before episode E, surface cards for `noticed`/`grounded` words
  that appear in E's subtitles. Priming measurably increases subsequent
  incidental pickup — you turn passive watching into scheduled review.
- **Post-episode consolidation.** After E, review the words that actually
  appeared, while episodic context is still available as a retrieval cue.
- **Massed-practice guard.** Never test a word within N hours of a passive
  encounter; that's cramming and the spacing effect says it's near-worthless.

---

## 4. Relationship to the existing state ladder

The current ladder stays — it describes *acquisition*, while FSRS describes
*scheduling*. They are orthogonal and complementary:

```
encountered → noticed → grounded → retrievable → maintained
     │           │          │            │            │
  passive     lookup    primed      FSRS card    FSRS mature
  exposure                          created       (S > 30d)
```

FSRS state is created when a word reaches `grounded`. Below that, a word is not
a card yet — it is accumulating passive exposure, which is the correct treatment
and something Anki-first workflows get wrong by carding everything immediately.

---

## 5. Data model

Per-word FSRS state, stored alongside the existing `word_stats` entry:

```jsonc
{
  "stability": 12.4,          // days
  "difficulty": 5.8,          // 1-10
  "due": 1785000000,
  "last_review": 1783900000,
  "state": "review",          // new | learning | review | relearning
  "reps": 7, "lapses": 1,

  // immersion extensions
  "passive_since_review": 6,
  "distinct_contexts": 4,
  "modalities": { "audio_text": 5, "text_only": 1 },
  "last_passive": 1784800000
}
```

Review log rows (needed for parameter optimization — FSRS cannot be tuned
without full history):

```jsonc
{ "word_key": "…", "rating": 3, "state": "review", "due": …,
  "stability": …, "difficulty": …, "elapsed_days": …, "last_elapsed_days": …,
  "scheduled_days": …, "review_time": …, "duration_ms": 3400 }
```

---

## 6. Parameter tuning

Two tiers, because they tune on different timescales:

1. **FSRS's 19 params** — cold-start with defaults, then run the standard FSRS
   optimizer once ~200+ reviews exist. **The existing `anki_reviews` history is
   valid training data and must be migrated, not deleted**, or we throw away
   months of signal and start cold.
2. **Immersion params** (`w_pe`, `w_ctx`, `m_mode`, `w_lookup`, `λ`) — no
   off-the-shelf optimizer. Start from literature-informed priors, expose in
   settings, and validate against measured retention (we log everything needed
   to check calibration: predicted R vs actual pass rate).

The honest caveat: tier 2 is a hypothesis. The mechanisms are well-supported
individually, but the specific functional forms and weights here are my
construction, not established results. They need to be checked against your own
retention data, which is exactly why the calibration logging is in from day one.

---

## 7. Removal scope

Anki surface currently spans ~250 references:

| file | refs |
|---|---|
| `animepi_deploy/web/app.js` | 102 |
| `animepi_deploy/animepi_web.py` | 58 |
| `animepi_deploy/animepi_learning.py` | 50 |
| `animepi_deploy/web/index.html` | 29 |
| `animepi_anki_addon/` | whole directory |
| `AnimePi-Anki.ankiaddon` | built artifact |
| 4 test files | 19 |

Preserved: `anki_reviews` / `anki_review_order` history, renamed into the new
review log for optimizer bootstrapping.

---

## Sources

- [The FSRS Algorithm — py-fsrs](https://deepwiki.com/open-spaced-repetition/py-fsrs/5-the-fsrs-algorithm)
- [A technical explanation of FSRS — Expertium](https://expertium.github.io/Algorithm.html)
- [fsrs4anki](https://github.com/open-spaced-repetition/fsrs4anki) (MIT)
- [The role of variable retrieval in effective learning — PNAS](https://www.pnas.org/doi/10.1073/pnas.2413511121)
- [Variation in encoding context benefits item recognition — Memory & Cognition](https://pmc.ncbi.nlm.nih.gov/articles/PMC12053356/)
- [Incidental vocabulary learning with subtitles: number of exposures — PLOS One](https://journals.plos.org/plosone/article?id=10.1371%2Fjournal.pone.0246933)
- [Incidental L2 vocabulary acquisition through viewing L2 television — SSLA](https://www.cambridge.org/core/journals/studies-in-second-language-acquisition/article/abs/incidental-vocabulary-acquisition-through-viewing-l2-television-and-factors-that-affect-learning/0E45A630F37C48A5BDB6CC3F725ADDC9)
- [Spacing repetitions over long timescales: a reconsolidation explanation — Frontiers](https://www.frontiersin.org/journals/psychology/articles/10.3389/fpsyg.2017.00962/full)
