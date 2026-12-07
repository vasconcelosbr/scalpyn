// MTF_PREVIEW_SERVER_CLOCK: freshness uses the HTTP server clock, advanced by
// monotonic elapsed time. A wrong workstation clock must not reject live data.
export function createMTFPreviewClock(monotonic = () => performance.now(), wall = () => Date.now()) {
  let reference: {server: number; received: number} | null = null;
  const now = () => reference ? reference.server + Math.max(0, monotonic() - reference.received) : wall();
  return {
    now,
    observe(date: string | null, started: number) {
      if (!date) return;
      const server = Date.parse(date), received = monotonic();
      if (!Number.isFinite(server) || !Number.isFinite(started) || received < started) return;
      // HTTP Date has whole-second resolution. Include its rounding interval
      // and the full request duration as a conservative upper bound: uncertainty
      // may expire a preview sooner, but never extends its server deadline.
      const upper = server + 1000 + (received - started);
      reference = {server: reference ? Math.max(now(), upper) : upper, received};
    },
  };
}
