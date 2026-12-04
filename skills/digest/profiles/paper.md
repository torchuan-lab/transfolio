# Paper digest

Use Keshav's Three-Pass method. In `skim`, put the takeaway and the strongest supported result in `Summary`. Put the 5Cs under `Navigation` with the evidence lines worth reading next.

## 5Cs

For the first pass, cover **Category** (what kind of paper this is), **Context** (related work and the gap), **Correctness** (assumptions that support the claim), **Contributions** (what the authors add), and **Clarity** (what the presentation makes easy or hard to verify).

## Method

For the second pass, organize the argument with QALMRI. State the broad and narrow **Question**, the **Alternatives** and baselines, and the **Logic** by which the study could distinguish them. Explain the **Method** in the order needed to reproduce or understand it. Use Andrew Ng's figure-first approach. Start with the core figure or table, state what its axes, groups, and conditions mean, and trace the system or experiment that produced it. Identify architecture, data splits, controls, and relevant hyperparameters.

## Results

Report QALMRI **Results** for each major comparison with exact values, units, baselines, denominator or uncertainty where available, and test conditions. Keep absolute changes and relative changes distinct. Tie each table or figure reference to the corresponding physical `evidence.md` lines. For financial reports, retain statement periods, reporting units, GAAP or Non-GAAP definitions, YoY or QoQ comparison periods, and guidance ranges and assumptions.

## Limitations

For the third pass, explain the QALMRI **Inferences** the results support. Use MIT's Virtual Re-implementation approach to walk through what you would need to reproduce the work. Name hidden assumptions, absent measurements or dependencies, failure cases, and limits on generalization. Attribute author-stated limitations and label your own critique. When capture yielded only the abstract, state what results, figures, or implementation details are unavailable and anchor only the claims the capture supports.

Give `evidence.md` line anchors next to key facts, metrics, assumptions, and exact quotations. Confirm that the cited lines support each claim as written.
