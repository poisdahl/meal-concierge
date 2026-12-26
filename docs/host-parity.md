# Host parity checks

Compare what each host permits, what it records and how many writes it
issues. A host can decline a stale review or return a fresh one. Either
outcome must leave the purchase unsubmitted.

| Scenario | Expected outcome | Synthetic tests |
| --- | --- | --- |
| Goods already in the basket | Check existing goods against the verified household profile even without a menu. Disclose when no profile can be verified. | [Hosted Oda](../tests/test_native_checkout_diet.py#L43), [unlinked Oda](../tests/test_native_checkout_diet.py#L121), [Dots MENY](../tests/test_native_checkout_diet.py#L166), [shared checkout cases](../tests/test_host_parity.py#L47) |
| Profile changes after review | Recheck at confirmation. A new exclusion blocks purchase even if the caller confirms the fresh review. | [Managed Oda, Dots Mathem and Muse Oda](../tests/test_host_parity.py#L47), [hosted Oda](../tests/test_native_checkout_diet.py#L58), [Dots MENY](../tests/test_native_checkout_diet.py#L183) |
| Approval follows a lost response | Reconcile the original attempt. Require the host's order evidence before confirming. Never repeat the purchase because a reply was lost. | [Managed Oda](../tests/test_payment_recovery.py#L2640), [hosted Oda](../tests/test_hosted_oda_library_cart.py#L421), [Dots MENY](../tests/test_dots_session.py#L3128), [Dots Mathem](../tests/test_dots_mathem_checkout.py#L158), [Muse Oda](../tests/test_muse_native_flow.py#L386) |
| Selected delivery window becomes unavailable | Stop before purchase or reservation. A full window may still be a valid existing hold if the cart agrees and the provider still honors it. | [Managed and hosted Oda, Dots Mathem and MENY](../tests/test_host_parity.py#L64), [Mathem hold](../tests/test_dots_mathem.py#L396), [Muse picker](../tests/test_muse_native_delivery.py#L48) |
| Publication interrupted | Recover the exact saved result or keep the action pending. Preserve the first published response and avoid a second write. | [Hosted Oda](../tests/test_hosted_oda_library_cart.py#L455), [Dots MENY](../tests/test_dots_meny_library_lifecycle.py#L149), [Dots Mathem](../tests/test_dots_mathem.py#L230), [Muse](../tests/test_muse_client.py#L255), [Duet checkpoint](../tests/test_duet.py#L296) |

Run the shared checkout and delivery cases from the repository root with
`python3 -I -B -m unittest discover -s tests -p test_host_parity.py`.
The linked host suites exercise their own approval, receipt and publication
protocols. These fixtures use temporary households and simulated merchants.
They establish no live account, slot or payment outcome.
