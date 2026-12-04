import assert from "node:assert/strict";
import { afterEach, beforeEach, describe, test } from "node:test";
import {
  $,
  advanceSeconds,
  advanceUntil,
  elapsed,
  frozen,
  loaderShown,
  makeHass,
  media,
  mountCard,
  nanitDevice,
  neverStarts,
  playing,
  reset,
  resetCalls,
  setHass,
  setInView,
  setPageHidden,
  streams,
  withState,
} from "./harness.mjs";

beforeEach(playing);
afterEach(reset);

const withRoute = (hass, route) =>
  withState(hass, "camera.nursery_camera", "streaming", {
    ...hass.states["camera.nursery_camera"].attributes,
    stream_route: route,
  });

describe("stream watchdog", () => {
  test("a healthy stream is never remounted or reset", async () => {
    const hass = makeHass();
    const card = await mountCard(hass);
    await advanceSeconds(600);

    assert.equal(streams.mounted, 1);
    assert.deepEqual(resetCalls(hass), []);
    assert.ok(!loaderShown(card));
  });

  test("a stream that never starts is remounted, then the backend is reset", async () => {
    neverStarts();
    const hass = makeHass();
    await mountCard(hass);

    await advanceUntil(() => streams.mounted > 1, 16, "first remount");
    assert.equal(elapsed(), 14);
    assert.deepEqual(resetCalls(hass), []);

    await advanceUntil(() => resetCalls(hass).length > 0, 60, "backend reset");
    assert.deepEqual(resetCalls(hass)[0].data, { entity_id: "camera.nursery_camera", skip_if_recent: true });
    // The light reset only, never a reload of the whole integration.
    assert.deepEqual(hass.calls.map((c) => c.service), ["nanit.reset_stream"]);
  });

  test("a player nested in ha-web-rtc-player is watched too", async () => {
    media.element = "nested";
    const hass = makeHass();
    await mountCard(hass);
    await advanceSeconds(60);
    assert.equal(streams.mounted, 1);

    frozen();
    await advanceUntil(() => streams.mounted > 1, 10, "remount after the stall");
  });

  test("a player with a picture but no video gets a longer startup budget", async () => {
    media.element = "img";
    await mountCard(makeHass());

    await advanceUntil(() => streams.mounted > 1, 31, "remount");
    assert.equal(elapsed(), 29);
  });

  test("an empty player gets the normal startup budget", async () => {
    media.element = "none";
    await mountCard(makeHass());

    await advanceUntil(() => streams.mounted > 1, 16, "remount");
    assert.equal(elapsed(), 14);
  });

  test("a stream that freezes after playing is remounted, then the backend is reset", async () => {
    const hass = makeHass();
    await mountCard(hass);
    await advanceSeconds(30);
    frozen();

    const frozeAt = elapsed();
    await advanceUntil(() => streams.mounted > 1, 10, "remount after the stall");
    assert.ok(elapsed() - frozeAt <= 9);

    await advanceUntil(() => resetCalls(hass).length > 0, 60, "backend reset");
  });

  test("a stream that recovers after a remount is not reset", async () => {
    neverStarts();
    const hass = makeHass();
    await mountCard(hass);
    await advanceUntil(() => streams.mounted > 1, 16, "first remount");
    playing();
    await advanceSeconds(600);

    assert.deepEqual(resetCalls(hass), []);
    assert.equal(streams.mounted, 2);
  });

  test("remounts are capped while the stream stays dead", async () => {
    neverStarts();
    const hass = makeHass();
    await mountCard(hass);
    await advanceSeconds(600);

    // Without the reload budget it would remount every 15 s, 40 times.
    assert.ok(streams.mounted <= 25, `${streams.mounted} remounts in 10 min`);
  });

  test("backend resets back off, doubling up to 15 minutes", async () => {
    neverStarts();
    const hass = makeHass();
    await mountCard(hass);
    await advanceSeconds(60 * 60);

    const times = resetCalls(hass).map((c) => c.at / 1000);
    const gaps = times.slice(1).map((t, i) => t - times[i]);
    assert.ok(times.length >= 5, `only ${times.length} resets in an hour`);
    gaps.forEach((gap, i) => {
      const spacing = Math.min(45 * 2 ** i, 900);
      assert.ok(gap >= spacing, `reset ${i + 2} came ${gap} s after the one before, wanted ${spacing} s`);
    });
    // Capped: a dead stream is still reset at least every 15 min and a bit.
    assert.ok(gaps.at(-1) <= 900 + 60, `last gap ${gaps.at(-1)} s`);
  });

  test("the backoff starts over once the stream has played for a while", async () => {
    neverStarts();
    const hass = makeHass();
    await mountCard(hass);
    await advanceUntil(() => resetCalls(hass).length >= 3, 600, "three resets");
    const lastReset = elapsed();

    playing();
    await advanceSeconds(15);
    frozen();
    await advanceUntil(() => resetCalls(hass).length >= 4, 600, "fourth reset");

    // Three resets in a row wait 180 s for the next. After good playback the
    // first one waits only the 45 s minimum again.
    assert.ok(elapsed() - lastReset < 180, `next reset ${elapsed() - lastReset} s after the last`);
  });
});

describe("hidden tab", () => {
  test("a hidden page with a paused player is not remounted or reset", async () => {
    const hass = makeHass();
    await mountCard(hass);
    await advanceSeconds(30);

    // A background tab may refuse play() too.
    media.paused = true;
    media.resumable = false;
    await setPageHidden(true);
    await advanceSeconds(600);

    assert.equal(streams.mounted, 1);
    assert.deepEqual(resetCalls(hass), []);
  });

  test("a dead stream is not reset while the page is hidden", async () => {
    neverStarts();
    const hass = makeHass();
    await mountCard(hass);
    await setPageHidden(true);
    await advanceSeconds(600);

    assert.equal(streams.mounted, 1);
    assert.deepEqual(resetCalls(hass), []);
  });

  test("a reset pending when the page is hidden does not fire", async () => {
    neverStarts();
    const hass = makeHass();
    await mountCard(hass);
    await advanceUntil(() => streams.mounted > 1, 16, "first remount");
    await setPageHidden(true);
    await advanceSeconds(600);

    assert.deepEqual(resetCalls(hass), []);
  });

  test("back on the page, a paused player is played again in place", async () => {
    const hass = makeHass();
    await mountCard(hass);
    await advanceSeconds(30);
    media.paused = true;
    await setPageHidden(true);
    await advanceSeconds(120);

    await setPageHidden(false);
    assert.equal(media.plays, 1);
    await advanceSeconds(60);
    assert.equal(streams.mounted, 1);
  });

  test("back on the page, a player that stays dead is remounted within seconds", async () => {
    const hass = makeHass();
    await mountCard(hass);
    await advanceSeconds(30);
    media.paused = true;
    media.resumable = false;
    await setPageHidden(true);
    await advanceSeconds(120);

    await setPageHidden(false);
    const back = elapsed();
    await advanceUntil(() => streams.mounted > 1, 8, "remount after resume");
    assert.ok(elapsed() - back <= 3, `remounted ${elapsed() - back} s after the return`);
  });

  test("a quick return to the page still gets the fast check", async () => {
    await mountCard(makeHass());
    await advanceSeconds(30);
    media.paused = true;
    media.resumable = false;
    await setPageHidden(true);
    await advanceSeconds(5);

    await setPageHidden(false);
    const back = elapsed();
    await advanceUntil(() => streams.mounted > 1, 8, "remount after resume");
    assert.ok(elapsed() - back <= 3, `remounted ${elapsed() - back} s after the return`);
  });

  test("a page restored from the back/forward cache plays the paused player", async () => {
    const hass = makeHass();
    await mountCard(hass);
    await advanceSeconds(30);
    media.paused = true;

    window.dispatchEvent(new Event("pageshow"));
    assert.equal(media.plays, 1);
  });

  test("window focus alone does not count as a return to the page", async () => {
    const hass = makeHass();
    await mountCard(hass);
    await advanceSeconds(30);
    media.paused = true;

    window.dispatchEvent(new Event("focus"));
    assert.equal(media.plays, 0);
  });

  test("a card scrolled out of view is not remounted, and plays again in view", async () => {
    const hass = makeHass();
    await mountCard(hass);
    await advanceSeconds(30);

    media.paused = true;
    await setInView(false);
    await advanceSeconds(600);
    assert.equal(streams.mounted, 1);
    assert.deepEqual(resetCalls(hass), []);

    await setInView(true);
    assert.equal(media.plays, 1);
    await advanceSeconds(60);
    assert.equal(streams.mounted, 1);
  });
});

describe("stream route", () => {
  test("a fallback from the local stream to the cloud remounts a player with no picture", async () => {
    neverStarts();
    let hass = withRoute(makeHass(), "local");
    const card = await mountCard(hass);
    await advanceSeconds(5);

    hass = withRoute(hass, "cloud");
    await setHass(card, hass);
    await advanceSeconds(1);
    assert.equal(streams.mounted, 2);
  });

  test("a fallback to the cloud leaves a player that shows a picture alone", async () => {
    let hass = withRoute(makeHass(), "local");
    const card = await mountCard(hass);
    await advanceSeconds(5);

    hass = withRoute(hass, "cloud");
    await setHass(card, hass);
    await advanceSeconds(5);
    assert.equal(streams.mounted, 1);
  });

  test("a move from the cloud to the local stream remounts even a playing player", async () => {
    let hass = makeHass();
    const card = await mountCard(hass);
    await advanceSeconds(5);

    hass = withRoute(hass, "local");
    await setHass(card, hass);
    await advanceSeconds(1);
    assert.equal(streams.mounted, 2);
    assert.deepEqual(resetCalls(hass), []);
  });

  test("a route change drops a backend reset still pending from the old route", async () => {
    neverStarts();
    let hass = makeHass();
    const card = await mountCard(hass);
    await advanceUntil(() => streams.mounted > 1, 16, "first remount");

    const changedAt = elapsed();
    hass = withRoute(hass, "local");
    await setHass(card, hass);
    // The old reset was due 20 s after the first remount. The new stream gets
    // its own startup budget before a reset of its own.
    await advanceUntil(() => resetCalls(hass).length > 0, 120, "reset for the new stream");
    assert.ok(elapsed() - changedAt >= 30, `reset ${elapsed() - changedAt} s after the route change`);
  });
});

describe("loader", () => {
  test("the loader hides once a frame is decoded", async () => {
    const card = await mountCard(makeHass());
    assert.ok(!loaderShown(card));
  });

  test("on the cloud stream the loader fails open after a few seconds", async () => {
    neverStarts();
    const card = await mountCard(makeHass());
    assert.ok(loaderShown(card));
    await advanceSeconds(5);
    assert.ok(!loaderShown(card));
  });

  test("on the local stream the loader stays up through the start, for at most 20 s", async () => {
    neverStarts();
    const card = await mountCard(withRoute(makeHass(), "local"));
    await advanceSeconds(10);
    assert.ok(loaderShown(card));
    await advanceSeconds(15);
    assert.ok(!loaderShown(card));
  });

  test("a turned off camera stops the watchdog and drops a pending reset", async () => {
    neverStarts();
    const hass = makeHass();
    const card = await mountCard(hass);
    await advanceUntil(() => streams.mounted > 1, 16, "first remount");
    await setHass(card, withState(hass, "switch.nursery_camera_power", "off"));
    await advanceSeconds(600);

    assert.equal(streams.mounted, 2);
    assert.deepEqual(resetCalls(hass), []);
    assert.equal($(card, "ha-camera-stream"), null);
  });

  test("after the camera turns off and on, the loader fails open again", async () => {
    neverStarts();
    const hass = makeHass();
    const card = await mountCard(hass);
    await advanceSeconds(5);
    await setHass(card, withState(hass, "switch.nursery_camera_power", "off"));
    await setHass(card, withState(hass, "switch.nursery_camera_power", "on"));

    assert.ok(loaderShown(card));
    await advanceSeconds(5);
    assert.ok(!loaderShown(card));
  });

  test("a sleeping camera never mounts a stream to watch", async () => {
    const hass = makeHass(nanitDevice({ power: "off" }));
    await mountCard(hass);
    await advanceSeconds(600);

    assert.equal(streams.mounted, 0);
    assert.deepEqual(resetCalls(hass), []);
  });
});
