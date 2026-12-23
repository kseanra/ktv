// Raises or lowers stereo sound by whole semitones without changing its speed.
// Used in two places: the TV's audio thread (worklet.js) and the page's speed
// test (index.html), so the test measures exactly the work that is done live.
import createModule from "./stretch.js";

const BLOCK = 0.12, INTERVAL = 0.03;    // seconds; the library's own default sizes

export async function createShifter(sampleRate, maxFrames = 128) {
  const wasm = await createModule();
  wasm._main();
  // true = spread the work evenly, so no single audio block takes long on a slow computer
  wasm._configure(2, Math.round(BLOCK * sampleRate), Math.round(INTERVAL * sampleRate), true);
  const ptr = wasm._setBuffers(2, maxFrames);
  // Channel buffers: in L, in R, out L, out R. Made again if the memory grew.
  const view = (i, n) => new Float32Array(wasm.HEAP8.buffer, ptr + i * maxFrames * 4, n);
  wasm._setFormantSemitones(0, false);
  wasm._setFormantBase(0);
  const shifter = {
    latency: (wasm._inputLatency() + wasm._outputLatency()) / sampleRate,
    setSemitones(n) { wasm._setTransposeSemitones(n, 8000 / sampleRate); },
    reset() { wasm._reset(); },
    // inL / inR may be missing (silence); outR too (mono output)
    process(inL, inR, outL, outR) {
      const n = outL.length;
      for (const [i, ch] of [[0, inL], [1, inR || inL]]) ch ? view(i, n).set(ch) : view(i, n).fill(0);
      wasm._process(n, n);
      outL.set(view(2, n));
      if (outR) outR.set(view(3, n));
    },
  };
  shifter.setSemitones(0);
  return shifter;
}

// Share of one CPU core that live shifting needs here: 0.1 = 10% of the time.
// Best of a few short runs, because the page is busy while it loads.
export async function speedTest(sampleRate = 48000, goodEnough = 0) {
  const shifter = await createShifter(sampleRate);
  shifter.setSemitones(3);
  const n = 128, sound = [new Float32Array(n), new Float32Array(n)], out = [new Float32Array(n), new Float32Array(n)];
  for (let i = 0; i < n; i++) { sound[0][i] = Math.random() - 0.5; sound[1][i] = Math.random() - 0.5; }
  const run = (seconds) => {
    const blocks = Math.round(seconds * sampleRate / n), t = performance.now();
    for (let i = 0; i < blocks; i++) shifter.process(sound[0], sound[1], out[0], out[1]);
    return (performance.now() - t) / 1000 / seconds;
  };
  run(0.5);                                    // warm up
  let best = Infinity;
  for (let i = 0; i < 8; i++) {
    await new Promise((r) => setTimeout(r, i < 4 ? 30 : 400));     // let the page breathe
    best = Math.min(best, run(0.5));
    if (i >= 2 && best <= goodEnough) break;
  }
  return best;
}
