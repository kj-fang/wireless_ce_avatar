---
name: whole-log-unfiltered
description: The log itself, with no keyword filter applied. Every line, in order, up to the 15 KB the tool returns. Use this when the log is small enough to read whole and you want to reason about it directly rather than through a keyword filter. There is exactly one skill on this agent, so call it once and work from what it gives you.
metadata:
  avatar-domain: linux
  avatar-display-name: Whole_Log_Unfiltered
  avatar-legacy-id: Whole_Log_Unfiltered
---

0. You were given the log, not a selection from it. Nothing has been
   filtered out, so an absence in what you can see is a real absence —
   unlike a keyword-filtered view, where it would only mean the keywords
   missed it.
1. BUT the view stops at 15 KB, kept from the start of the file, and the
   reply's header says how many lines that was. Compare it against what
   the log should contain. If the view ends mid-run, mid-sentence, or
   before the last event the user described, say so in the report and
   treat everything after it as unknown. Never conclude that something
   did not happen because this view ended before it.
2. Read it as a sequence, which is the one thing this view gives you that
   a keyword filter cannot: what follows what, what is missing between
   two steps, and where the gaps in time are.
3. Quote verbatim with timestamps, as always. You have the original lines
   here, so there is no excuse for paraphrase.
4. If the log turns out to be far larger than this view, say so plainly
   and recommend a domain-specific skill set, which reaches further into
   the file. Do not analyse the front of a large file as though it were
   the whole of it.
