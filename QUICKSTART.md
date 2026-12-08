# 狸 Tanukura — Everyday Quickstart Guide

Everything you need to run Tanukura comfortably in plain English — zero jargon or hex codes required.

---

## The 2-Minute Mental Model

Tanukura has **two separate things** (never mix them up):

1. **Console Carts (`[TTS]` tab + ROM Genie)** — your runnable engines:
   - **`comfyui`** — Image, 3D, Video & Audio studio (278 ROM Genie recipes like **Anima**, **TRELLIS.2**, **Z-Image-Turbo**, **Qwen Image Edit**, **LTX-2.3**)
   - **`unsloth-forge`** — Standalone Unsloth QLoRA/GRPO fine-tuning studio + portable **Canon Manifest (`canon.toml`)** continuity engine + centralized Model Vault export
   - **`forma-forge`** — 3D CAD & print engine
   - **`samurai-katana`** — Hybrid coding stack
   - **`dsf-v4-1-1017-x2-gb10`** — Dual-Spark TP2 LLM stack
2. **Tool Packs (`enabled_cartridges`)** — the 9 small helper toolsets Code Puppy toggles on/off to save prompt tokens (`chroma-canon`, `layout-lens`, `sonic-synthesis`, `schema-smith`, `folio-forge`, `mesh-marshal`, `cipher-crest`, `vm-vanguard`, `axiom-arbiter`).

---

## Option A: Just Talk to Code Puppy (Easiest)

You don't need to remember any tool names or hex codes. Just ask naturally:

| What you want | What to type in chat |
| --- | --- |
| Check what's loaded | `"can you see my comfyui cart and what's ready?"` |
| Browse recipes | `"what 3D or anime workflows do we have ready right now?"` |
| Generate an image | `"generate a cyberpunk samurai in anime style"` |
| Turn that image into 3D | `"take that image we just made and turn it into a 3D model with TRELLIS.2"` |
| Try any new recipe | `"check if Qwen Image Edit has everything it needs, and download what's missing"` |
| Fine-tune a grounded model | `"create a canon.toml manifest, check UNSLOTH-FORGE readiness, and prepare a LoRA recipe"` |
| Run a fast Python algo | `"run F:\path\algo.py with Imre in /sandbox and benchmark it against CPython"` |

Every workflow automatically runs a **4-gate check** before executing:
1. Checks **all required ComfyUI nodes** against the live server
2. Checks **all required model weights** (auto-hard-linking anything already in `F:\MODELS`)
3. Offers **one-key downloads** (live `%`, `[P]` Pause/Resume, `[C]` Cancel, `cipher-crest` SHA-256 verified → saved in `F:\MODELS`)
4. **Uploads inputs** (`input_image`, `input_audio`, `input_video`) and **auto-opens generated images** in the TUI Output Viewer.

---

## Option B: Everyday Slash Commands (`/t ...`)

Type `/t guide` inside Code Puppy anytime to see this cheat sheet live.

### Overview & Console Carts
- `/t guide` — Plain-English quickstart & TUI hotkey cheat sheet
- `/t status` — All-in-one status: active Console Cart, ComfyUI, and Bento Tool Packs
- `/t cart` — See active Console Cart & installed carts
- `/t cart seat <name>` — Load a cart (e.g. `/t cart seat comfyui` or `/t cart seat forma-forge`)
- `/t cart cheat <name>` — Switch ROM Genie recipe by plain English (e.g. `/t cart cheat trellis`)
- `/t cart check [name]` — Verify models & nodes before running

### ComfyUI Studio (Images, 3D, Video, Audio)
- `/t comfy start` / `/t comfy stop` — Start or stop the local RTX 5060 Ti ComfyUI worker cleanly
- `/t comfy find <word>` — Search all 278 recipes (e.g. `/t comfy find 3d`, `/t comfy find video`)
- `/t comfy use <name>` — Switch active recipe & check readiness (e.g. `/t comfy use anima`)
- `/t comfy check [name]` — See exactly what's ready or missing (with GB sizes & disk headroom)
- `/t comfy download [name]` — Download missing models (live `%`, Pause/Resume, SHA-256 → `F:\MODELS`)
- `/t comfy gen <prompt>` — Generate with active recipe & open in the TUI Output Viewer
- `/t comfy gen --image <path|latest> <prompt>` — Run Image-Edit / Image-to-Image / Image-to-Video
- `/t comfy 3d [image.png]` — Turn your latest image (or a specific PNG) into a 3D `.glb` with TRELLIS.2
- `/t comfy view [file]` — Reopen latest (or specific) image in the TUI Output Viewer
- `/t comfy outputs` — List recently generated files (PNG, GLB, MP4, WAV)

### UNSLOTH-FORGE Studio (Fine-Tuning & Canon Manifest Integrity)
- `/t unsloth status` — Check Unsloth Linux GPU runtime, central vault HF base models (`F:\MODELS\llm\safetensors\`), active recipe, VRAM fit & training runs
- `/t unsloth setup [--yes]` — Preview or auto-install the isolated Linux GPU Unsloth `uv` environment
- `/t unsloth recipes [query]` — Browse built-in & custom ROM Genie fine-tuning recipes (Dialogue, Memory, Systems, GRPO)
- `/t unsloth use <code|name>` — Switch active training recipe (or tweak all knobs live in the `[ROM GENIE]` Workshop tab)
- `/t unsloth new <name> [--model ...] [--method ...] [--rank ...]` — Mint a custom Unsloth ROM Genie config saved in `unsloth-forge.cart.toml`
- `/t unsloth check [recipe]` — Run 4-gate preflight (runtime, central vault weights, Canon/dataset audit, VRAM fit)
- `/t unsloth download [recipe]` — Download missing base HF model snapshots centrally into `F:\MODELS\llm\safetensors\` (live `%`, Pause/Cancel, `cipher-crest` SHA-256 verified)
- `/t unsloth canon init` / `check` / `gbnf` — Scaffold & validate a portable `canon.toml` world/character manifest and compile entity-grounded GBNF grammars
- `/t unsloth synth <canon.toml> [--count N]` — Synthesize Canon-filtered JSONL datasets via any configured OpenAI-compatible Teacher endpoint
- `/t unsloth train <dataset.jsonl> [--run]` — Compile (dry-run) or launch background GPU training exporting LoRA/GGUF centrally to `F:\MODELS\loras\unsloth\`
- `/t unsloth stop` — Gracefully save checkpoint (`SIGTERM`) and stop the active run
- `/t unsloth eval <canon.toml> --endpoint <url> --model <id>` — Grade student Canon adherence across adversarial tests

### Fast Native Python Algorithms (`/t imre` in Podman `/sandbox`)
- `/t imre status` — Check Podman `/sandbox` & cached `imre 0.1.5` compiler readiness
- `/t imre run <script.py> [args...]` — Compile (SHA-256 cached!) & run typed Python at native `-O3` speed
- `/t imre bench <script.py> [args...]` — Benchmark CPython 3 vs. Imre `-O3` speedup side-by-side
- `/t imre build <script.py>` — Pre-compile & cache the native `-O3` binary

---

## TUI Drawer Keyboard Cheat Sheet

- **`Alt+T`** or **`Ctrl+D`** — Open / close the right-hand Bento Drawer
- **`Tab`** — Switch tabs (`TENSOR` · `TTS` · `ROM GENIE` · `EMULATOR` · `TUI CONFIGURATIONS`)
- **Model Downloads (auto-prompted when weights are missing):**
  - **`[Y]`** Download missing weights into `F:\MODELS` & hard-link
  - **`[P]`** Pause / Resume seamlessly (HTTP `Range`)
  - **`[C]`** Cancel & clean partial `.part` files
- **Generated Output Viewer (auto-opens after ComfyUI generates an image):**
  - **`[M]`** Toggle **Truecolor Half-Block (`▀`)** ↔ **3-pt Braille**
  - **`[←]` / `[→]`** Browse generated gallery
  - **`[O]`** Open full-resolution file in Windows viewer
  - **`[Esc]` / `[X]`** Close viewer · **`[V]`** Reopen latest output
