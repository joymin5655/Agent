## Intent

<!-- What this changes, why now, and what breaks if it is not done. A reviewer judges the intent first; the diff only shows the what. -->



## Summary

<!-- 1-3 bullets. -->

- 

## Test plan

<!-- The exact commands you ran and their results (e.g. `bash core/tests/review-md-test.sh` → 12 passed). Then the domain checks a human should still do. -->

- [ ] `bash core/tests/verify-all.sh` (or the narrower tests this change reaches) → 
- [ ] Domain check for a human: 

## Screenshots

<!-- UI changes only: before / after. Delete this section otherwise. -->

## Risk

<!-- Paste the `risk=` field from `bash core/infra/review-tier.sh --staged` (e.g. `tier=1 ... risk=none`). Tick any area crossed and give the user-approval trail. -->

`risk=`

- [ ] `data` — production data migration
- [ ] `secrets` — credentials / env vars
- [ ] `deploy` — function / worker bundle
- [ ] `payment` — billing / payment code
- [ ] `domain-output` — uncertainty / quality fields

If any ticked: user approval reference (chat link / issue / verbal):

## Related

<!-- Link issues, prior PRs, design docs. -->

- 

---

🤖 Generated / co-authored with an AI assistant — code reviewed by the listed author.
