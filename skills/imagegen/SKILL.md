---
name: "imagegen"
description: "Generate or edit raster images (photos, e-commerce visuals, illustrations, textures, mockups, or transparent-background cutouts) using structured prompting, reference artifacts, and visual self-verification. Use when creating a new bitmap image, transforming an existing image, or deriving visual variants from uploaded reference artifacts. Do not use when editing existing SVG/vector/code-native assets or building HTML/CSS/canvas visuals directly."
---

# Image Generation Skill

Generate or edit high-quality raster images using this platform's built-in image generation and artifact tools.

## Platform tools

- **`load_skill_resource`**: Read L3 reference guides bundled in this skill (`references/prompting.md`, `references/sample-prompts.md`).
- **`load_artifacts`**: Inspect user-uploaded input images and visually verify generated output artifacts (`img_...png`). Note: `load_artifacts` temporarily injects image bytes only for the **immediate next model turn**, so load input images right before drafting the prompt (not before `load_skill` or `load_skill_resource`).
- **`generate_image`**: Primary image generation and editing tool.
  - `prompt` (required): Structured visual prompt.
  - `size` (optional): `'1024x1024'`, `'1024x1536'`, `'1536x1024'`, or `'auto'`.
  - `quality` (optional): `'low'`, `'medium'`, `'high'`, or `'auto'`.
  - `n` (optional): Number of images to generate (default `1`).
  - `reference_artifact_filenames` (optional): Exact session artifact filenames to pass as reference or edit target images.
  - `model` (optional): Leave omitted or `null` to use the platform default image model unless the user explicitly requests a different model.

## When to use / When not to use

- **Use** for new raster images (product shots, e-commerce hero visuals, lifestyle photos, illustrations, mockups, infographics), reference-guided generation, or edits (background replacement, compositing, lighting changes, cutouts).
- **Do not use** when editing existing SVG/vector/logo systems or producing deterministic HTML/CSS/canvas/code-native output.

## Workflow (follow every step in order)

1. **Step 1 (Required — Read L3 Prompting Principles):**
   Call `load_skill_resource(skill_name="imagegen", file_path="references/prompting.md")` before drafting any generation or edit prompt so you follow the structure, specificity policy, invariants, text-rendering, and use-case rules.
2. **Step 2 (Read L3 Prompt Recipes when matching a template):**
   Call `load_skill_resource(skill_name="imagegen", file_path="references/sample-prompts.md")` when adapting a structured recipe for the detected use case (for example `product-mockup`, `photorealistic-natural`, `identity-preserve`, `compositing`, `ui-mockup`, or `logo-brand`).
3. **Step 3 (Inspect Input Artifacts & Classify Intent):**
   If the user uploaded or referenced session artifacts (such as `[Uploaded Artifact: "<filename>"]`), call `load_artifacts(artifact_names=[...])` **right before** drafting the prompt.
   - Classify intent as **generate** (new image, optionally with style/subject references) or **edit** (modifying an existing image while preserving parts of it).
   - Explicitly label each input image's role (`Image 1: product reference`, `Image 1: edit target`, `Image 2: style reference`, etc.).
4. **Step 4 (Draft Structured Prompt & Call `generate_image`):**
   Format the prompt with the concise labeled schema below (keeping only lines that materially help per `references/prompting.md`). Explicitly state invariants for edits and product preservation, and pass all input images via `reference_artifact_filenames=[...]`. Use `quality="high"` for final commercial/e-commerce visuals unless the user asks for a quick draft. Leave `model` omitted unless explicitly requested.
5. **Step 5 (Required — Visual Self-Check of Generated Output):**
   After `generate_image` returns `filename` (e.g., `img_xxx_0.png`), call `load_artifacts(artifact_names=[filename])` to visually inspect the generated image against:
   - Subject accuracy and framing
   - Product packaging, logo, label, and text fidelity
   - Human anatomy and hands (when a model is present)
   - Lighting, composition, and constraints/invariants
   If there is an obvious defect violating critical constraints (such as altered/garbled packaging, deformed hands, or wrong product), perform **one** targeted single-change retry via `generate_image` (repeating all invariants) and re-inspect the new output.
6. **Step 6 (Accurate Delivery — Verbatim `media_url`):**
   Summarize the result concisely (filename, size, key visual choices, and any refinement performed). Whenever referencing a download/view link in Markdown text, **copy the exact `media_url` returned by `generate_image` verbatim character-for-character — NEVER truncate, shorten, rewrite, re-encode, or manually retype the signed URL or token**.

## Use-case taxonomy (exact slugs)

**Generate:**
- `photorealistic-natural` — candid/editorial lifestyle scenes with real texture and natural lighting.
- `product-mockup` — product/packaging shots, e-commerce main images, catalog imagery, merch concepts.
- `ui-mockup` — app/web interface mockups and wireframes.
- `infographic-diagram` — diagrams/infographics with structured layout and verbatim text.
- `logo-brand` — logo/mark exploration, vector-friendly.
- `illustration-story` — comics, narrative scenes, editorial illustration.
- `stylized-concept` — style-driven concept art, 3D/stylized renders.
- `historical-scene` — period-accurate scenes.

**Edit:**
- `text-localization` — translate/replace in-image text while preserving layout.
- `identity-preserve` — try-on or person-in-scene; lock face/body/pose.
- `precise-object-edit` — remove/replace a specific element.
- `lighting-weather` — change lighting, time of day, or atmosphere only.
- `background-extraction` — clean cutout / transparent-style isolation.
- `style-transfer` — apply reference style to a new subject/scene.
- `compositing` — merge multiple images with matched lighting and perspective.
- `sketch-to-render` — turn drawing/line art into a photoreal render.

## Shared prompt schema

Use only the lines that materially improve clarity:

```text
Use case: <taxonomy slug>
Asset type: <where the asset will be used>
Primary request: <user's main request>
Input images: <Image 1: role; Image 2: role> (optional)
Scene/backdrop: <visual setting>
Subject: <main subject>
Style/medium: <photo/illustration/3D/etc>
Composition/framing: <framing, angle, placement, negative space>
Lighting/mood: <lighting + mood>
Color palette: <palette notes>
Materials/textures: <surface details>
Text (verbatim): "<exact text>"
Constraints: <invariants to keep and defects to avoid>
Avoid: <negative constraints>
```

## Reference map

- `references/prompting.md` — **Required** prompting principles, specificity policy, invariants, text rules, and platform parameter notes.
- `references/sample-prompts.md` — Copy/paste prompt recipes aligned with the use-case taxonomy.
