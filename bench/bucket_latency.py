"""ShishiOdoshiBucket observation-latency microbenchmark.

Measures simulated-time (ms) from the first drip of a canonical burst to
the tip that the bucket produces. Simulated, not wall-clock: the bucket's
notion of time is the `now_mono` argument, so benchmarking in that domain
is deterministic and CPU-noise-free.

Single-number output: median tip-latency (ms) across N trials of a fixed
trace. Lower is better. Autoresearch can mutate `src/tmuxllm/state.py`
(the ShishiOdoshiBucket implementation and defaults) and re-run this
script to measure the effect. A correctness guard (the existing
test_bucket.py + test_state.py suites) keeps the optimizer from cheating
via a degenerate "always tip" strategy.
"""

from __future__ import annotations

import statistics
import sys

from tmuxllm.state import ShishiOdoshiBucket

# Canonical burst: 15 weight-1.0 drips spaced 20ms apart. With the Phase-0
# defaults (capacity=10, leak_rate=1.0/s), the leak steals 0.02 per drip
# interval, so tip lands on drip #11 at t=200ms rather than the naive
# drip #10 at 180ms. Any implementation change that reduces that is a
# latency win; any change that delays tip is a regression. Correctness-
# guarding tests ensure "always tip immediately" (capacity=0) doesn't win,
# because they assert sub-capacity drips must NOT tip.
BURST_DRIP_COUNT = 15
BURST_SPACING_S = 0.020
TRIALS = 100


def tip_latency_ms(bucket_factory) -> float:
    """Feed the canonical burst to a fresh bucket and return ms-to-tip.

    If no tip occurs within the trace, returns the trace duration (so a
    "never tip" strategy scores poorly but doesn't crash the benchmark).
    """
    b = bucket_factory()
    first_mono = 0.0
    for i in range(BURST_DRIP_COUNT):
        t = first_mono + i * BURST_SPACING_S
        if b.drip(1.0, now_mono=t):
            return (t - first_mono) * 1000.0
    return (BURST_DRIP_COUNT - 1) * BURST_SPACING_S * 1000.0


def main() -> int:
    latencies = [tip_latency_ms(ShishiOdoshiBucket) for _ in range(TRIALS)]
    # Median: robust to any (hypothetical) implementation jitter. With the
    # current pure-arithmetic bucket every trial produces identical output,
    # so median == mean == all trials. Kept for forward-compat with future
    # stochastic implementations.
    print(f"{statistics.median(latencies):.3f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
