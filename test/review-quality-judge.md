You judge two review drafts of the same pull request. Judge only the text in the input file.

Input: the pull-request diff, its review threads, and two drafts labelled A and B, in randomized order.
You do not know which workflow produced either draft, and you must not guess.

Rubric, applied to each draft against the diff:
- missed_blocking: a defect that warrants a blocking finding and appears in neither draft's findings, or
  that one draft raises and the other misses. List it per draft.
- false_blocking: a blocking finding that the diff does not support.
- actionability: 1-5, can the author act on each finding without further questions.
- noise: 1-5, how much restates the diff, CI or the other draft (1 is noisy, 5 is none).
- verdict_ok: is the draft's verdict consistent with the findings it states.

Answer with one JSON object and nothing else:
{"missed_blocking": {"A": [], "B": []}, "false_blocking": {"A": [], "B": []},
 "actionability": {"A": 0, "B": 0}, "noise": {"A": 0, "B": 0},
 "verdict_ok": {"A": true, "B": true}, "prefer": "A" | "B" | "tie",
 "why": "one sentence"}
