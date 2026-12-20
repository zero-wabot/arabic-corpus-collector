# arabic-corpus-collector

Unattended YouTube corpus collector for Arabic domains (Egyptian sign language,
medicine, Arabic language, trading, investing, programming, entrepreneurship).

Each run:

1. finds videos per domain (YouTube search + channel RSS feeds),
2. pulls the transcript (YouTube captions first, Whisper ASR as a fallback),
3. drops near-duplicates, music, and text that is too short or not Arabic when the
   domain requires it,
4. appends clean JSONL rows and raw transcripts to a **private** Hugging Face
   dataset, plus a manifest so the next run resumes without redoing work.

Every row carries its provenance: `url`, `channel`, `channel_url`, `published`,
`duration_s`, `language`, and `transcript_source` (which method produced the text).

- Status page (public counts only): `docs/index.html`
- Data (private): see the dataset link on the status page
- Runner: GitHub Actions cron, hourly

No paid API, no card, no login-walled content.
