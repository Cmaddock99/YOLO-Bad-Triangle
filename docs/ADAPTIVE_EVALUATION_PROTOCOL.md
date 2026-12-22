# Adaptive Evaluation Protocol v2

Version 2, **in force since 2026-12-21** (Colin approved it that day). Reason: the 2026-12-21 peer review. Results measured earlier keep their version 1 verdicts.

**How to read this file:** part A lists what version 2 changes. Part B is version 1, word for word. Where they disagree, part A wins.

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
