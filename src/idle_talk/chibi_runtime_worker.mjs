// chibi-runtime (simulacra-inc/chibi-runtime、Apache-2.0。Rust の WebAssembly) で chibi-tts を動かすワーカー。
//
//   node chibi_runtime_worker.mjs <chibi-runtime の package フォルダ> <chibi-tts の .gguf> <chibi-yomi の .gguf> <words.tsv>
//
// chibi_server ([chibi].engine = "runtime") が子プロセスとして起動し、標準入力・標準出力で 1 行 1 つの JSON をやりとりする。
//   起動後: {"ready": true, "voices": [...], "sample_rate": 24000, "memory_mb": N}
//   要求:   {"text": str, "voice": int, "speed": float, "pitch_shift": float, "pitch_range": float}
//   応答:   {"ok": true, "samples": N, "pcm": base64 (float32 LE), "memory_mb": N} か {"ok": false, "error": str}
// モデルはローカルのファイルから読み、通信しない (WebAssembly の import は throw・Error・メモリだけ)。
import { readFile } from "node:fs/promises";
import { createInterface } from "node:readline";
import { pathToFileURL } from "node:url";
import { join } from "node:path";

const [pkg, ttsPath, yomiPath, wordsPath] = process.argv.slice(2);
if (!wordsPath) {
  process.stderr.write("usage: node chibi_runtime_worker.mjs <package> <tts.gguf> <yomi.gguf> <words.tsv>\n");
  process.exit(2);
}
const mod = (p) => import(pathToFileURL(join(pkg, p)).href);
const [{ Speaker, runtime: ttsRuntime, limitPeak }, { runtime: yomiRuntime }, { place }, { finished, sentences }] =
  await Promise.all([mod("js/tts.mjs"), mod("js/yomi.mjs"), mod("js/load.mjs"), mod("js/frontend.js")]);

const [tts, yomi, ttsBytes, yomiBytes, words] = await Promise.all([
  ttsRuntime(), yomiRuntime(), readFile(ttsPath), readFile(yomiPath), readFile(wordsPath, "utf8"),
]);
place(yomi, new Uint8Array(yomiBytes));
const reader = yomi.Reader.from_reserved();
reader.set_dictionary(words);
place(tts, new Uint8Array(ttsBytes));
const speaker = new Speaker(tts.Synthesizer.from_reserved(), reader);
const memoryMb = () => (tts.wasm_memory().buffer.byteLength + yomi.wasm_memory().buffer.byteLength) / 1e6;

// 文に分けて合成する (Speaker.speak と同じ分け方)。読めない文は 0 サンプル。
function speak({ text, voice = 0, speed = 1, pitch_shift = 0, pitch_range = 1 }) {
  if (!Number.isInteger(voice) || voice < 0 || voice >= speaker.voices.length) throw new Error(`no voice ${voice}`);
  const chunks = [];
  for (const sentence of sentences(finished(String(text)))) {
    for (const u of speaker.utterances(sentence)) {
      chunks.push(speaker.synthesizer.synthesize(Uint32Array.from(u.ids), Uint32Array.from(u.stress), voice, speed,
                                                 pitch_shift, pitch_range, 0, new Float32Array(0), new Float32Array(0)));
    }
  }
  const audio = new Float32Array(chunks.reduce((n, c) => n + c.length, 0));
  let at = 0;
  for (const c of chunks) {
    audio.set(c, at);
    at += c.length;
  }
  limitPeak(audio);
  return audio;
}

const send = (obj) => process.stdout.write(JSON.stringify(obj) + "\n");
speak({ text: "準備。" });  // 初回の遅れをここで済ませる
send({ ready: true, voices: speaker.voices, sample_rate: speaker.sampleRate, memory_mb: memoryMb() });

for await (const line of createInterface({ input: process.stdin, crlfDelay: Infinity })) {
  if (!line.trim()) continue;
  try {
    const audio = speak(JSON.parse(line));
    const pcm = Buffer.from(audio.buffer, audio.byteOffset, audio.byteLength).toString("base64");
    send({ ok: true, samples: audio.length, pcm, memory_mb: memoryMb() });
  } catch (e) {
    send({ ok: false, error: String(e?.message ?? e).slice(0, 200) });
  }
}
