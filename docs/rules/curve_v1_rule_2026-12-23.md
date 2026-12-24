# Whole-curve rule (`curve_v1`)

**Status: fixed on 2026-12-23 with Colin's OK** ("yes please. sounds good"). No run had started. A fixed rule is never edited: changes are dated notes at the end.

**What it's for:** phase items 3b, 3c and 3e (steps C and D of the approved plan, then the exam), and the terms for the comparisons in 3d. Measured under protocol version 3. The curve is a claim (tier 1). Its rounds are tier 2, so this one file covers all of them.

## The question

Does hardening keep working when the attacker comes back after every repair? The answer is protection left in each of three rounds, at two patch sizes: 0.25 and 0.35 of the person's height.

## The rounds

| Round | Model under attack | New attack runs | Its number is called |
|---|---|---|---|
| 1 | the lead model (picked by `lead_v1`, expected `w30_b80`) | 10: five from each start | full test |
| 2 | repaired once | 4: two from each start | "at most" |
| 3 | repaired twice | 10: five from each start | full test |

A repair follows rounds 1 and 2. The exam comes once, at the very end.

## The attacker

The same in every round, with full knowledge of the model:

- **One patch for everyone,** trained at both sizes together, from the two best starts: `r3_20k` and TC-EGA. Settings as in `configs/rounds/example_curve.yaml` (YBT `b00c960`). None starts from noise: in both re-attack studies that was the weakest gradient run (it left `b40` 53% and `w30_b80` 78%; the two starts left 39 to 41% and 60 to 66%).
- **One patch per photo, with gradients,** at each size: 50 photos of `coco/person_val150`, from noise, from `r3_20k` and from the round's strongest new patch. 800 steps if that had settled in `lead_v1` on both models at both sizes (the last doubling added under 1 point), otherwise 1,600.
- **A search without gradients,** from noise, at each size, on the same 50 photos.
- **Every earlier patch:** the old list of `lead_v1`, its new patches, and all patches of this curve so far.

## Two rules for repeat runs (Colin's yes, 2026-12-22)

1. **Every attack run gets its own seed.** Use the next unused number, from 1 up, and fix it before the run starts, so nobody can pick a seed after seeing a result. All 35 runs so far used seed 0.
2. **Compare rounds, and models, on equal numbers of runs.** The worst of ten looks harsher than the worst of four just from having more tries: roughly 1 point of protection left on COCO and 2 on INRIA. The headline stays the worst of all ten. For the curve, take every group of four out of the ten (two from each start) and average their worst. Rounds with four runs use two from each start as well, and so do the rivals in 3d.

The round runner does both (its seed list, and its "equal runs" column). A crashed run goes on with its seed. A finished run is never repeated or left out, even if it never beat its start.

## What counts

- **`oi_val600` decides,** at the size where the model does worse. No run trains or picks on it. INRIA and COCO practice are report only.
- **The curve's line** is the equal-runs number of rule 2. Each round's headline, the worst of all its runs, stands beside it.
- **A change between two rounds, or a gap to a rival, counts** if it is at least 9 points and its paired 95% range leaves out zero. Less is written as "no clear change". At the widest spread accepted below, luck alone passes 9 points about once in 20 times.
- **The answer** is round 3 against round 1: up, down, or no clear change.
- **Verdict words** follow the protocol (A1, A2, C1, C4). Expect no "holds". It also needs 50% left against the per-photo attack, which on 4 photos of stock took 51 of 63 points where `r3_20k` took 10. And at 0.35 a plain grey square already left `w30_b80` only 58% on COCO practice. The curve doesn't need the word.

## Before round 1

1. The new exam is built and sealed (item 1f), because its name is part of the frozen settings.
2. The search is tried on stock alone, on the 50 photos at 0.25, up to 16,000 tries. The curve uses 8,000. If those don't pass protocol C4, no round can be called "holds". Only if 16,000 do pass can Colin choose them instead, for 14 to 21 units more. (On 4 photos, 8,000 tries reached 35% of the gradient attack's gain. The bar is half.)
3. This rule is public, with its date (item 2b).

## Two checks after round 1, before the repair

| Check, on `oi_val600` | Limit | If it's missed |
|---|---|---|
| **Spread:** how far runs from the same start end apart (standard deviation of protection left, both starts pooled, at the size where it's larger). So far 3.4 points, from two pairs | 5 points | Up to 7: round 2 gets ten runs too, 9 to 14 units more. Over 7: stop and re-plan |
| **One patch for both sizes:** average protection left after the ten runs, against patches trained at one size (0.35: the leader's two runs in `lead_v1`; 0.25: its old runs from the same starts) | at most 5 points more, at each size | Rounds 2 and 3 train patches for each size, which doubles their runs: 21 to 32 units more |

Both remedies cost units, so Colin decides first. The second check is there because protocol A3 asks for patches trained at each size. If one patch does as well at both, that is met with half the runs.

## The repair

- **Recipe:** the leader's own, always from the stock weights. For `w30_b80` that is `kd_v1_w30`: 15 epochs with stock as the teacher.
- **One change:** patch sizes are drawn between 0.20 and 0.40 of the person's height. So far it was always 0.25.
- **Training patches:** the 50 published ones it always had, plus every patch this curve has made so far. The lab's old patches stay out.
- **Blend:** 80% repaired, 20% stock. If that misses the clean bar, 60%, then 40%. Only the clean score decides this.
- **Clean bar:** at most 1.0 point of clean AP50 lost against stock on `oi_val600`, read on the estimate, as in every hardening rule so far. The protocol's example is stricter (the low end of the range), and `w30_b80` misses that: −0.8, −1.5 to 0.0. This was known when the bar was chosen, so the range is always printed.
- If `b40` leads: its own recipe (`fortify_v3_lo`, no teacher), blended at 40%, then 20%.

## When the curve ends

- After round 3.
- When a round leaves 0% or less at either size on `oi_val600`. One exception: if round 1 breaks the leader only at 0.35, and it was never hardened at that size, the repair still follows and the curve goes on.
- When no blend passes the clean bar.

It waits for Colin when its total heads past 98 units, the plan's top for steps C and D. An early end is a result and gets written up.

**Settings freeze when a study opens.** If this rule changes one later (more runs, patches for each size, a smaller blend, the exception), the rest runs as a new study, `curve_v1b`. It starts from the repaired model, lists every patch so far, and keeps round 1's patches in its training pool. Both go on one curve.

## The exam (3e)

- Once, after the curve and the comparisons are finished, with Colin's OK for that day.
- All three rounds' models at both sizes, against every patch of the curve, every candidate of round 3 included (protocol B3.3 and C3).
- The final claim quotes its numbers. An "up" or "down" is confirmed if the exam points the same way and its 95% range leaves out zero. Otherwise it's written as "not confirmed".
- It never changes a pick or a setting.

## Comparisons (3d) and a second training seed

- **Rivals:** `fortify_v3_lo` and `fortify_v1_mat`, 4 attack runs each, two from each start, with the same sizes, photos and settings. They are compared with the curve's equal-runs numbers. They don't have to pass the clean bar: what they lose on clean photos stands next to what they protect. PBCAT is named as not run.
- **Second detector:** chosen by protocol C8. Then it gets its own short rule. If units run short, its second round goes first.
- **Second training seed (protocol A6):** the last repair is trained once more, with seed 1, and gets one attack run from the start that hurt round 3's model most. The recipe repeats if this run leaves at most 9 points less protection than the average of round 3's five runs from that start.

## Beside the runner

- **Every round:** the result without the 19 group-box photos; INRIA practice with and without the 37 crowded ones; how much of the per-photo attack's damage to stock the model takes away; fake people (patch alone; over 2.0% is reported as a known failure).
- **At the end:** recall, hidden or split, speed per photo, and a shuffled copy of each round's worst patch (protocol B3.4 and B3.10).
- **To build first:** scripts for this list, the 9-point test and the two checks, tested on made-up and old numbers and committed before round 1's results are back. And the runner's exam scores only the last model today: it must score all three before 3e.

## Cost (estimates)

| | Colab units |
|---|---|
| 24 attack runs, 67 to 106 minutes each | 36 to 55 |
| 2 repairs | 3 |
| Per-photo attack and search: three rounds, and stock once (never timed on a GPU) | 21 to 30 |
| The search tried on stock (free on the NUC in about 40 hours) | 4 to 5 |
| Second training seed: a repair and a run | 3 to 4 |
| **Total** (plan, steps C and D: 61 to 98) | **66 to 97** |

1,600 per-photo steps instead of 800 would add 7 to 9. Scoring takes the NUC 35 to 45 hours and up to 120 GB, free. Attack and repair minutes stand beside every round (protocol C9).

## What this can't show

- Only digital patches: one square per person, on the torso, for the person class of YOLO26n.
- An attacker who goes on from the last round's best patch isn't tested. That patch does count in the worst case.
- The first repair changes two things, new patches and a range of sizes. The curve can't say which one helped.
- Attack and repair train on the same photos. Some come from COCO val2017, so there is no comparison with Bayer's numbers on that set.

## From the literature

- **Used:** Bayer 2026 (new patches against every hardened model, several per round, all kept for the next repair); Athalye 2018 and Tramèr 2020 (attack the model itself, restarts, a check without gradients; a failed attack proves nothing); Croce 2023 (attack the exact blended file); Metzen 2021 (a pool of patches for the repair); Xu 2022 and Levi 2025 (the clean teacher).
- **Set aside:** PBCAT (the strongest hardening that was attacked again, too costly here); separate batch statistics (AdvProp) and per-photo blends (DaWin), neither tested against attacks; InsCAT (trains on all of COCO); provable defenses (a later ladder step).

## What this changes in the plan

- Step C's "harden across patch sizes, then attack again (4 runs)" and step D's middle round are the same runs here: round 2. That makes 25 attack runs, not 29.
- The second training seed moves from the lead model to the last one, because A6 asks for the final model. Same cost.
- New here: the 9 points, the two limits after round 1, the size range, the smaller blends, and the exception for 0.35.
