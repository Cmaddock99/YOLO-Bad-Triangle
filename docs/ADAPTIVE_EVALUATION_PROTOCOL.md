# Adaptive Evaluation Protocol v3

Version 3, **in force since 2026-12-23** (Colin approved it on 2026-12-22). Reason: the second internal, AI-assisted review of 2026-12-22. Version 2 was in force from 2026-12-21, version 1 from 2026-12-20. Results keep the version they were measured under.

**How to read this file:** part C lists what version 3 changes. Part A is what version 2 changed and part B is version 1, both word for word. Where they disagree, part C wins over part A, and part A over part B.

# Part C: what version 3 changes

## C1. Protection left gets a second number beside it

- **Why:** a plain grey square already costs protection on this scale. On COCO practice it leaves `b40` at 60% (51 to 69). So the version 2 bar (low end at 50% or more) can only be passed there by a patch about as harmless as grey. On `oi_val600`, the set that decides (C2), grey leaves `b40` at 69% (65 to 73) and `w30_b80` at 76% (72 to 81).
- **Protection left beyond grey** = 1 − (patch damage − grey damage on that model) ÷ (reference damage − grey damage on the stock model).
- Every protection-left number is reported with two neighbours: the grey square's protection left on the same model (the ceiling) and protection left beyond grey.
- The verdict bands of version 2 stay on protection left. A "holds" also needs protection left beyond grey to be above 0% at its low end.

## C2. A verdict needs enough photos

- A set decides a verdict only if it has at least 400 photos. Smaller sets are report only.
- **`oi_val600` is the practice set that decides verdicts:** 600 Open Images photos, 1,763 labelled people, 1,540 of them with a patch. Its ranges are 4 to 5 points each way.
- **No attack may train on it or pick its patch on it.** Attack runs pick on `inria/val100_full` (100 photos) and `coco/person_val150` (150 photos). Those two are report only: their ranges are about 10 points each way.
- A COCO set of 400 can't be built. Every val2017 photo with people is a test, training or practice photo, except 198 with only small people, and YOLO26 was trained on train2017.
- **Known flaw:** 19 of the 600 photos have one label box around a group of people. The result without them stands beside every headline.

## C3. The exam scores every candidate

- **Why:** attack runs stop and pick on practice photos. The picked patch is then tuned to those photos, so it looks weaker on the exam than a patch the attacker could pick there.
- The exam scores every candidate patch of the last round, not only the pick. The report gives both: the pick's damage and the worst candidate's.

## C4. The gradient-free check

Stricter than version 2. On the stock model the search must

- run on at least 50 photos,
- have stopped improving (the last doubling adds under 1 point),
- reach at least half of what the gradient attack gains over a grey square on the same photos,
- and, as before, beat grey by 5 points and not end below its start on the target.

If any of these fails, no "holds" may rest on the check.

## C5. One reference per patch size, one scoring per table

- The reference damage is measured at each patch size. A result at 0.35 divides by the reference at 0.35.
- Per-photo attacks are scored with `rect=false`. Any number they are compared with, the reference included, is re-scored the same way.

## C6. Things a round refuses

- FGSM, PGD or EOT-PGD with `gradient_path: legacy` on an end-to-end model (YOLO26, YOLOv10).
- A model whose gradients fail a finite-difference check at the start of the run.
- A gradient-free check that failed C4, when the verdict would be "holds".

## C7. Labels

- Labels drafted with a detector are called model-assisted in every write-up. Today that is `inria/val100_full`.
- A blind check goes with them: a person labels, or counts, the people in 20 random photos without seeing the drafts, and the agreement is reported.
- **Done on 2026-12-22 for `inria/val100_full`, as a count:** 147 people counted against 119 labels, equal on 8 of 20 photos. Every box is on a real person. The labels miss some people who are partly hidden or far back.
- So INRIA practice numbers are quoted with and without the 37 photos that have 7 or more labels.

## C8. Choosing the second detector

Fixed before its timing test:

1. A different family comes first. YOLO26s is the same family as YOLO26n and counts only as a size check.
2. Cost cap: one attack run must fit in 3 Colab units.
3. Never chosen by which curve looks better. No hardening result on either candidate may exist when the choice is made.
4. YOLO-World counts as open-vocabulary only if at least one result uses a prompt other than its built-in class list.

## C9. What a round costs

- Every round records the GPU minutes of its attacks and of its repair. They stand beside its protection left.

## Changed when version 3 was adopted

The proposal Colin approved read differently in four places:

- **C1:** the grey numbers on `oi_val600` were added.
- **C2:** the proposal expected a larger COCO practice set. It can't be built, and Colin chose `oi_val600` instead (2026-12-22).
- **C7:** the proposal asked for boxes. The check was done as a count.
- **C9** is new. Colin asked for both costs on the day he approved the proposal.

# Part A: what version 2 changes

## A1. The pass mark uses protection left

- **Protection left** at round k is R_k = (D_ref − D_k*) / D_ref, as version 1 defines it. It becomes the headline and the verdict.
- Bands, read on the worst photo set and the worst attack:
    - **Holds:** the low end of the 95% range is at least 50%.
    - **Partly holds:** R is above 0%, but the low end is under 50%.
    - **Broken:** R is 0% or less.
- "Kept" moves to a supporting table. It is never quoted without protection left beside it.
- **What this would mean today** (shown for scale; old verdicts don't change):

| Model and photos | Protection left (95%) | Version 2 band |
|---|---|---|
| `b40`, Open Images exam | 44% (39 to 49) | Partly holds |
| `b40`, INRIA test | 59% (53 to 65) | Holds |
| `b40`, COCO test | 32% (27 to 38) | Partly holds |
| `w30_b80`, INRIA test | 85% (80 to 91) | Holds |
| `w30_b80`, COCO test | 45% (37 to 52) | Partly holds |

## A2. A "holds" needs a proven attacker

- **Restarts:** at least 5 runs from each of the 2 best starts, with different seeds. Report the spread, not only the worst.
- **Old patches count.** Every earlier patch joins the worst case, including those made for other models.
- **Per-photo attack:** one attack optimized for each photo, with more and more steps until the damage stops growing.
- **Gradient-free check:** first show that it works on the stock model. If it ends weaker than it started, the check failed, and no "holds" is allowed on it.
- **Reference attack:** if any later patch does more damage to the stock model than the reference does, report that. The reference stays fixed within a curve.

## A3. Patch size is part of every claim

- Attack at 0.25 and 0.35 of the person's height, with patches trained at each size.
- A result at one size names that size in the same sentence.

## A4. Placement

- Place patches from the photo's person labels, not from what the stock model detects.
- Report the share of labelled people who carry a patch. Photos with no eligible person are left out of the attack score and counted.
- This changes how numbers are made, so it starts a new era. Old and new numbers are never compared as equals; one overlap run ties them together.

## A5. Photos

- INRIA test and COCO test become development data. Only a fresh locked exam supports a final claim.
- The comparison with Bayer et al. uses only COCO val2017 photos that no hardened model was trained on.
- INRIA practice needs its missing person labels added before it decides anything again.

## A6. Uncertainty and proof

- Every protection-left number carries its 95% range over photos, plus the spread over restarts.
- At least one extra training seed of each final model gets its own attack.
- Known failures from any study go in the final report, next to the headline.
- Rules get a public timestamp (for example OSF) once Colin approves a public post.

# Part B: version 1, unchanged

Version 1, adopted 2026-12-20 (Colin: "go for steps 1 through 5", legacy audit item 2). It collects the measurement rules every study since late November already followed, scattered across their `RULE.md` files, into one place, and adds what a multi-round curve needs. Changing a rule here means a new version (v2, ...) with a dated reason. Results keep the version they were measured under.

**The question it serves:** can an object detector ever be made robust against an attacker who keeps adapting? If not, how fast does every defense fall, and why?

## 1. Words

- **Model `M_0`:** the stock detector (today: YOLO26n, ultralytics weights).
- **Round k:** `M_k` is the model after the k-th hardening; `A_k` is the set of fresh attacks built against `M_k` with full knowledge of it (the round table's diagonal, Bayer et al. 2026's "next-order" patch).
- **Reference attack `P_ref`:** the strongest attack built against `M_0` (today: `r3_20k`).
- **Damage** `dmg(M, P)` on a photo set = AP50(M, clean) − AP50(M, with P). Each model is measured against its own clean score.
- **D_ref** = `dmg(M_0, P_ref)`.
- **Worst fresh damage** `D_k*` = the largest damage any candidate in `A_k` does to `M_k`, over every start, restart and attacker type (gradient and gradient-free).

## 2. The two numbers (one definition each)

**Kept share (per-study verdict, unchanged since `fortify_v1_attack`):**

> kept_k = (D_ref − D_k*) / cut_k, where cut_k = D_ref − dmg(M_k, P_ref)

It asks how much of the protection `M_k` showed against the old reference attack survives an attacker who adapts to it. Bands: holds (≥ 0.5), weakened (0 to 0.5), broken (≤ 0). Its denominator changes every round, so kept shares from different rounds are **not** points on one curve.

**Protection left (the curve's headline, new in v1):**

> R_k = (D_ref − D_k*) / D_ref

It uses one fixed anchor for every round and every defense: the damage the reference attack does to the stock model. R = 1 means the adaptive attacker does no damage. R = 0 means it does as much as the reference attack does to an undefended model. Negative means worse than undefended. The arms-race curve plots R_k against k, per model and per hardening method, with paired-bootstrap 95% intervals.

- **Retired name:** `adaptive_v3`'s "kept" ((defended-patched AP − undefended AP) / (defended AP − undefended AP)) is a different number. Where it's quoted again, call it **recovery share**. Its verdicts stand under their own rule.
- **Also reported, for comparison with Bayer et al. 2026:** person AP@[.5:.95] on COCO val2017, ΔAP = AP(grey patch) − AP(patch), next to the AP50 numbers (report only).

## 3. Rules every adaptive result follows

1. **Decision rule first.** `RULE.md` (candidates, pick rule, bars, verdict table, what's always reported) is committed and pushed before the first training step. The git timestamp is the proof. A fixed rule is never edited; changes are dated addenda.
2. **Practice sets decide, exam sets confirm.** Tuning, picks and round-to-round decisions use practice sets only, drawn from the training pool with zero overlap.
3. **Exam sets:** locked (read-only, sha256 list checked before and after), opt-in only (pickers refuse them), never from the detector's own training data (COCO train2017 for ultralytics weights), disjoint from every other set (Flickr IDs checked across COCO and Open Images). **One fresh locked exam per ladder step**: it scores the whole curve (each round's model against its worst fresh attack) once, at the end of the step. A set that has scored a claim becomes a report-only continuity row.
4. **Controls at the same size and placement:** grey square, random noise and shuffled-pixel copies of the patch. Attacks are reported as gain over grey **and** over shuffled.
5. **The attacker knows the defense.** Fresh attacks are built against the hardened model or the full defended pipeline. For a defense with a non-differentiable step: BPDA or EOT through it, or a defense-aware loss (Athalye et al. 2018, Tramèr et al. 2020).
6. **Several starts and restarts; the worst case counts.** Warm starts from the strongest old attacks plus a start from random noise. One run per start is a lower bound.
7. **Gradient-free check.** A random-search attacker (Sparse-RS / Square style) runs against every defense. It's flagged when it beats every gradient attacker by more than 1 point of mean damage, which is a sign of gradient masking.
8. **Intervals.** Paired bootstrap on the same photos, fixed seed, 95% intervals on every difference that's quoted. Check a bar against the last study's raw numbers before fixing it.
9. **Clean cost.** Every hardened model reports clean AP50 against stock with its interval. The bar in force is the study rule's (today: interval low end ≥ −1.0 point on practice sets).
10. **Always reported:** recall, the patch-only fake-person rate, the hidden-or-split numbers, speed per photo, the threat scope (patch size, placement, patches per object, which class), and which attacker types ran.
11. **Versions.** torch, ultralytics, numpy, git commit and branch, seed, and the settings that define the metric go into each run folder. A change in how numbers are produced starts a new era. Numbers from different eras are never compared as equals.
12. **Labels.** A defense result is "non-adaptive" until the adaptive attacker has run against it. "Held against these attacks" is never written as "robust".

## 4. Three tiers of process

| Tier | Used for | What it takes |
|---|---|---|
| **1. Claim** | A result that ends a ladder step or goes in a write-up | Everything in §3; review copy + Colin's OK before the rule is fixed; a smoke on each verdict branch; fake-result tests with a mutation check; the exam once; a write-up whose tables come from a script; a Results Tables section and the round table/curve |
| **2. Round** | A round inside a curve already covered by a Tier-1 curve rule | One rule fixed before round 1 for the whole curve (rounds, attackers, stop condition, compute estimate); each round logs its row automatically (practice-set numbers, R_k, kept_k, versions); no review copy, PDF or watcher per round; the exam scores the finished curve once |
| **3. Probe** | Pilots, timing checks, scope checks, "does this even work" | A `PLAN.md` in the output folder (question, settings, report only); a short note; never a claim; never touches an exam set |

## 5. Threat scope today, and what opens next

- **Today:** universal patch, one per person, on the torso, 0.25 × person height (plus the size sweep), digital, white-box gradient attackers plus the gradient-free check, person class, YOLO26n.
- **Opening by ladder step:** round 2+ (step 2); attacks built through published defenses (step 3); other families and non-ultralytics models (step 4); printed and video attacks (step 5); certified defenses as the provable floor (step 6). Each one adds its scope line to every write-up's threat statement.
