// The key change in the TV's audio thread. Messages in: {key} in semitones
// (0 = off: no work is done). Messages out: {latency} in seconds, or {error}.
import { createShifter } from "./shifter.js";

registerProcessor("key-change", class extends AudioWorkletProcessor {
  constructor() {
    super();
    this.key = 0;
    this.shifter = null;
    this.port.onmessage = (e) => {
      if (this.shifter && !this.key && e.data.key) this.shifter.reset();   // nothing left over from last time
      this.key = e.data.key;
      if (this.shifter && this.key) this.shifter.setSemitones(this.key);
    };
    createShifter(sampleRate).then((s) => {
      this.shifter = s;
      if (this.key) s.setSemitones(this.key);
      this.port.postMessage({ latency: s.latency });
    }).catch((e) => this.port.postMessage({ error: String(e) }));
  }
  process(inputs, outputs) {
    const [inL, inR] = inputs[0], [outL, outR] = outputs[0];
    if (this.shifter && this.key && outL) this.shifter.process(inL, inR, outL, outR);
    return true;
  }
});
