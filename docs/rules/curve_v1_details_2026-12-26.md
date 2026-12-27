# curve_v1: details fixed before its first attack run

**Written 2026-12-26. None of round 1's 18 runs had started, and no model had been repaired for it.** The rule itself, `curve_v1_rule_2026-12-23.md`, is unchanged. This page says what has been settled since then by that rule, how the rule is read where it leaves room, and which files are used.

What did exist: the result of `lead_v1`, and the scores of `w30_b80` and stock YOLO26n on clean photos and against older patches.

## What the rule left to later, and is settled now

1. **The model.** The curve starts from `w30_b80`, because `lead_v1` picked it.
2. **The old patches.** There are 53: the 38 old ones of `lead_v1`, 9 of its 26 extra old ones that joined by its rule, and its 6 new ones.
3. **The attack with one patch per photo** gets 1,600 steps, because in `lead_v1` it had not settled at 800 in 3 of 4 cases.
4. **The search without gradients** was tried on stock YOLO26n first (50 photos, patch size 0.25). It just misses the protocol's bar (C4), which is 50% of the gradient attack's gain over a grey square: 48.8% and 48.3% at 8,000 tries, 49.9% and 49.4% at 16,000, against two gradient runs. So the curve uses 8,000 tries, and no round can be called "holds".
5. **Cost.** By the rule, the curve waits for the author when it heads past 98 Colab units. The author decided before round 1 that it goes on in that case. The real cost will be reported.

## Round 1

| Runs | Model under attack | Seeds |
|---|---|---|
| 5 attack runs from `r3_20k`, both patch sizes together | `w30_b80` | 22 to 26 |
| 5 attack runs from TC-EGA, both patch sizes together | `w30_b80` | 27 to 31 |
| One patch per photo, and the search, at 0.25 | `w30_b80` | 32, 33 |
| The same | stock YOLO26n | 34, 35 |
| One patch per photo, and the search, at 0.35 | `w30_b80` | 36, 37 |
| The same | stock YOLO26n | 38, 39 |

Every seed was fixed before its run.

## Copied, not made again

For the patches that already exist, round 1 needs 342 sets of patched photos. 338 of them, with their 676 scores on `w30_b80` and stock YOLO26n, are taken from `lead_v1`: the same patches on the same photos at the same sizes. The other 4 sets are made and scored again and must equal `lead_v1`'s. Where the two studies of `lead_v1` had done the same work twice, nothing differed (see the note at the end of its rule).

## How the rule is read

1. **A run counts with its worst patch:** its best check or its last one.
2. **"At the size where the model does worse":** every round is read at its own weaker size, the one with the lower line. Both sizes are drawn on the same photos, so a change between rounds stays paired. Both sizes are shown.
3. **Edges:** a change of exactly 9 points is enough, and a range that touches 0 doesn't leave it out. A spread of exactly 5 points passes, and one of exactly 7 is still "up to 7". Exactly 5 points more pass too.
4. **Spread:** the squares around each start's own mean, added over both starts, divided by the number of runs minus the number of starts.
5. **One patch for both sizes:** the mean over the round's runs minus the mean over the old one-size runs, both from the round's own scores. Its range covers the photos only, so it is shown and not used.
6. **What the model takes away of the per-photo attack's damage to stock:** 1 − (damage of the attack made for the model) ÷ (damage of the attack made for stock), on the same photos at the same size.
7. **Fake people:** each patch alone, on 218 photos without people. One patch over 2.0% is enough for a known failure.
8. **Without some photos** (the 19 group-box photos, the 37 crowded ones), the worst patches are picked again, and so are the bootstrap draws.
9. **The exam:** a round's line and headline are made as on the practice photos, with the patches that counted there. A change is read at the sizes practice was read at. It is confirmed if it points the same way and its paired range leaves out 0; the 9 points aren't asked again. "No clear change" has nothing to confirm.

## Files

| What | SHA-256 |
|---|---|
| The rule (`curve_v1_rule_2026-12-23.md`) | `bbc8c50fe6187a11e7bf83d52f9982a82bd340ead5af882e3e70548b6609c433` |
| The settings, working file (`curve_v1.yaml`) | `37ec22f543319c58ffe9e27555d66e4ed005f38276a15d48264d0df47cc81f5c` |
| The same settings, public copy with 5 folder paths shortened (`curve_v1_settings_2026-12-26.yaml`) | `1f5c1f0474abc48168148ca3f4ad99b058012338777964e21f79d1866d862919` |
| The list of all 6,065 files round 1 uses on the GPU, code and photos included (`curve_v1_r1_attack_MANIFEST.json`) | `d14bb2411b700415b9f8c109d60a5eeda86c7a3fab8f12a57ee41f590d879b2d` |
| Reading script, the rule (`curve_read.py`) | `5a82f057bee5b877f238c7a20ef7835059f364257636707d12a6086e25680dac` |
| Reading script, the numbers that need a model (`curve_measure.py`) | `39bc0f887637573d8ceb46521ec5449e0d8c98d1956c37f6c403710b95aa7da6` |
| Reading script, the command (`read_curve.py`) | `41c4a918b3ca8a740448a9ce5183f045cb1d78a6ba6e8f9866e53c6daa3cce88` |

Both models, the reference patch, the grey square and the 53 old patches are in the settings file, each with its checksum. The scripts and the file list are not public yet; with these checksums a later change would show. If a script has to be corrected, a dated note will say so, as for `lead_v1`.
