# Rules fixed before their studies start

Each main study in this project gets its rule before its first run: what is tried, what is scored, and which result counts as what. This folder holds the rules for the next two studies. When they were published here, neither study had started.

| File | What it fixes | SHA-256 when published |
|---|---|---|
| [`curve_v1_rule_2026-12-23.md`](curve_v1_rule_2026-12-23.md) | **The main one.** Attack a hardened model, repair it, attack it again, for three rounds and at two patch sizes. Then one exam on locked photos | `bbc8c50fe6187a11e7bf83d52f9982a82bd340ead5af882e3e70548b6609c433` |
| [`lead_v1_rule_2026-12-23.md`](lead_v1_rule_2026-12-23.md) | Runs first: which of two hardened models the curve starts from | `20880eca3ed6c7a7c6b0656c63622e7cf342e886ec47c5f42a8379c643316150` |
| [`example_curve_b00c960.yaml`](example_curve_b00c960.yaml) | The settings both rules point to as `configs/rounds/example_curve.yaml` (YBT `b00c960`), with the checksums of the expected starting model and of every old patch it lists. A rule wins over this file | `6fd1787da60416b6bb406d3fbb74e714dad3fc09001df6b9b3470f03ca11b26b` |
| [`curve_v1_details_2026-12-26.md`](curve_v1_details_2026-12-26.md) | Added on 2026-12-26, before the first attack run of `curve_v1`: what was settled after its rule was fixed, how the rule is read where it leaves room, and the checksums of round 1's files | `9c4c2e0cca01c749ef9df85299956787d3584e535f686535037f1fc4020ee1b8` |
| [`curve_v1_settings_2026-12-26.yaml`](curve_v1_settings_2026-12-26.yaml) | Added with it: the settings `curve_v1` runs with | `1f5c1f0474abc48168148ca3f4ad99b058012338777964e21f79d1866d862919` |

Both studies are measured under version 3 of the [scoring protocol](../ADAPTIVE_EVALUATION_PROTOCOL.md).

## What the dates prove, and what they don't

- **Fixed on 2026-12-23** in the private working repo. For that date you have only the author's word.
- **Public since** the date of the release [`rules-lead_v1-curve_v1`](https://github.com/Cmaddock99/YOLO-Bad-Triangle/releases/tag/rules-lead_v1-curve_v1), which GitHub sets. Commit dates can be typed in by anyone, so don't rely on those.
- **Registered on OSF on 2026-12-24,** before the first run: [osf.io/cwb3a](https://osf.io/cwb3a), DOI [10.17605/OSF.IO/CWB3A](https://doi.org/10.17605/OSF.IO/CWB3A). This is the stronger proof. The author could change or delete a GitHub release, but a registration can't be edited, and withdrawing it leaves a public notice. It holds the files above, the scoring protocol, and one page that is only there: `lead_v1_details_2026-12-24.md`, on how `lead_v1` is read where the rule leaves room.
- **The details page and the settings of `curve_v1`** are public since the date of the release [`details-curve_v1`](https://github.com/Cmaddock99/YOLO-Bad-Triangle/releases/tag/details-curve_v1). That was after `lead_v1` had finished and before the first attack run of `curve_v1`. GitHub's time stamp is in UTC, so it says December 27; in the author's time zone it was still the 26th. They aren't part of the OSF registration.
- **The rules weren't written blind.** Both models had already been scored on the practice photos against older patches. That is why the lead-model rule says which model it expects to win. What didn't exist yet: any new attack run or repair for these two studies.
- **The exam photos (`oi_exam600`) were picked and locked before publication.** They were drawn in a seeded random order. An AI assistant looked at them and passed over 30, mostly photos with one label box around a whole group. No model has been scored on them. The list of their checksums has SHA-256 `00dad55717f99140d394ec0c3cd1c935d929d56c0e4d8f081ab897c26ce7944e`, so a later swap would show.

**Changes:** a fixed rule is never edited. Anything that has to change is added as a dated note at the end of its file, so the text above the note stays as it was. `lead_v1` has had a note since 2026-12-26; the text above the note still has the checksum in the table.

**About these copies:** the two rules and the protocol are byte for byte the working files. In the example settings, two folder paths were shortened, and in the settings of `curve_v1`, five. The program that runs the rounds (`scripts/run_rounds.py`) and the hardened models weren't public then. Since December 2026 `w30_b80` and the patch `r3_20k` are, in the release [`check-w30_b80-coco150`](https://github.com/Cmaddock99/YOLO-Bad-Triangle/releases/tag/check-w30_b80-coco150); their checksums are the ones in the settings file.

## Names used in the rules

| Name | What it is |
|---|---|
| `b40`, `w30_b80` | The two hardened YOLO26n models in the [main README](../../README.md#results-so-far-december-2026) |
| `fortify_v3_lo`, `kd_v1_w30` | The training runs behind them: `b40` is 40% of the first, `w30_b80` is 80% of the second, and the rest is stock YOLO26n |
| `fortify_v1_mat` | The first hardened model, from a pilot |
| `r3_20k` | The reference patch, trained against stock YOLO26n. Its damage there is what "protection left" is measured by |
| TC-EGA | A published patch (Hu et al., CVPR 2022), used as a second starting point |
| `oi_val600` | 600 Open Images practice photos. They decide |
| `coco/person_val150`, `inria/val100_full` | 150 COCO and 100 INRIA practice photos. Attack runs pick their patch on them |
| Protocol A1, B3.3, C4 and so on | Sections of the scoring protocol |
| Items 3a to 3e, steps B to E | Steps in the project's work plan: 3a is the lead-model study, 3b and 3c the curve, 3d the comparisons, 3e the exam |
| YBT and a code such as `b00c960` | The private working copy of this repo, and a commit in it. Those commits can't be opened here |
| Colab units, NUC | Paid GPU time, and the small computer without a GPU that does the scoring |
| Colin | The author of this repo |

Rules of the finished studies are in [Patch_Yolo](https://github.com/Cmaddock99/Patch_Yolo/tree/main/docs/research) (`*_rule_*.md`). Most of them were made public only after their study had run.
