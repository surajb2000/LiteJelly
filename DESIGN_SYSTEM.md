# LiteJelly Design System — **Cinema Obsidian**

> **Product Focus:** Personal multi-surface media server (Films, Shows, Anime, Live Player OSD, Per-User Profiles `/user`, Admin Console `/admin`) serving 10-foot Smart TVs, mobile phones, and desktop browsers from lightweight local servers (Linux, macOS, Windows, Android Termux).
> **Architecture Constraint:** Zero runtime build tools (`npm`, Vite, Tailwind); strict offline `'self'` Content Security Policy; Chrome 60+ baseline with `@supports` progressive enhancements; strict bundle budgets in [tests/test_architecture.py](file:///home/suraj/LiteJelly/tests/test_architecture.py).
> **Centralized Token Source:** [static/tokens.css](file:///home/suraj/LiteJelly/static/tokens.css)

---

## 1. Aesthetic Direction & Anti-Default Choices

1. **Cinema Obsidian Tonal Depth (not pure `#000` neon templates):** Media photography carries the color; UI surfaces recede into a cool midnight slate hierarchy (`#0a0f12` -> `#0f1418` -> `#171c20` -> `#1b2024` -> `#252b2e` -> `#303539`) separated by hairline `1px` translucent borders (`rgba(62, 72, 79, 0.6)`) rather than thick outlines or drop-shadow SaaS cards.
2. **Deliberate Two-Font Personality:** Expressive **Plus Jakarta Sans** (`600` / `700`) is reserved for showcase headlines, show/episode OSD headers, and key status pills; neutral **Inter** (`400` / `600` / `700` / `800`) carries navigation, dense settings, forms, and tabular metadata. Monospace (`--font-mono`) is restricted solely to diagnostic timings (`#player-stats`), Quick-Connect codes, and file-system paths — never decorative status badges.
3. **Adaptive Three-Footprint Ergonomics (`data-profile`):** Every color, radius, font step, hit-target minimum, and gutter scales through CSS custom properties across `phone` (`48px` tap floor), `desktop` (`44px` floor), and `tv` (`56px` target floor, `5%` overscan inset, `4px` D-pad focus halo + `1.08x` lift).
4. **Restraint in Ornamentation:** Avoid gratuitous all-caps tracked eyebrows above every section heading, middle-dot metadata soup in narrow chips, or idle bounce/entrance animations across whole grids. Reserve the hero scrim and single gliding indicator (`.pill-glider`) as the primary signature moments.

---

## 2. Color System & Verified Contrast Matrix

### 2.1 Surface Hierarchy (`data-theme`)

| Role | Token | Obsidian (Default) | OLED | Slate | Daylight |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Canvas | `--bg` | `#0f1418` | `#000000` | `#121923` | `#f5faff` |
| Deepest Recessed | `--surface-lowest` | `#0a0f12` | `#000000` | `#0c121a` | `#ffffff` |
| Navigation / Header | `--surface-low` | `#171c20` | `#0a0c10` | `#182230` | `#eff4f9` |
| Default Card | `--card-bg` | `#1b2024` | `#11141a` | `#1e2a3b` | `#eaeef3` |
| Hovered Card | `--card-hover` | `#252b2e` | `#191e26` | `#27364b` | `#e4e9ee` |
| Active Container | `--surface-highest` | `#303539` | `#232934` | `#31435c` | `#dee3e8` |
| Hairline Border | `--card-border` | `rgba(62,72,79,0.6)` | `rgba(62,72,79,0.6)` | `rgba(148,163,184,0.22)` | `rgba(189,200,209,0.85)` |

### 2.2 Ink & Semantic Tokens (WCAG Verified >= 4.5:1)

| Role | Token | Dark Surfaces (`obsidian`/`oled`/`slate`) | Daylight (`daylight`) | Verified Ratio |
| :--- | :--- | :--- | :--- | :--- |
| Primary Ink | `--text-primary` | `#dee3e8` | `#171c20` | `14.34:1` dark / `16.35:1` light |
| Secondary Ink | `--text-secondary` | `#bdc8d1` | `#3e484f` | `9.66:1` dark / `8.03:1` light |
| Muted Ink | `--text-muted` | `#a4b0b8` | `#535d64` | `7.41:1` dark (`4.54:1` worst) / `5.78:1` light |
| Default Accent | `--accent` | `#38bdf8` (`sky`) | `#0369a1` | `8.01:1` dark / `5.65:1` light |
| On-Accent Ink | `--accent-ink` | `#00354a` | `#ffffff` | `6.10:1` dark / `5.93:1` light |
| Success | `--ok` | `#34d399` | `#116932` | `8.93:1` dark / `6.14:1` light |
| Warning / Watched | `--warn` / `--watched-color` | `#fbbf24` | `#92400e` | `10.28:1` dark / `6.41:1` light |
| Danger / Error | `--danger` | `#ffb4ab` | `#ba1a1a` | `10.11:1` dark / `5.84:1` light |

*Rule:* Never communicate status by hue alone — always pair semantic color with a crisp SVG glyph or plain-text label (e.g., `✓ Watched`, inline validation text, `Connected`).

### 2.3 Material You Accent Seeds (`data-seed`)

Supported presets in `static/tokens.css` (dark defaults below, automatically paired with light-surface `[data-theme="daylight"][data-seed="..."]` WCAG AA overrides, plus runtime custom `#RRGGBB` hex computation in JS with automatic luminance threshold `luma > 0.55 ? '#04121f' : '#ffffff'` for `--accent-ink`):
- `sky` (default): `--accent: #38bdf8`, `--accent-secondary: #818cf8` (Daylight: `#0369a1` / `#4f46e5`, ink `#ffffff`)
- `amber`: `--accent: #f59e0b`, `--accent-secondary: #f97316` (Daylight: `#9a3412` / `#c2410c`, ink `#ffffff`)
- `rose`: `--accent: #fb7185`, `--accent-secondary: #ec4899` (Daylight: `#be123c` / `#db2777`, ink `#ffffff`)
- `emerald`: `--accent: #34d399`, `--accent-secondary: #10b981` (Daylight: `#047857` / `#059669`, ink `#ffffff`)
- `violet`: `--accent: #a78bfa`, `--accent-secondary: #8b5cf6` (Daylight: `#6d28d9` / `#7c3aed`, ink `#ffffff`)
- `cobalt`: `--accent: #60a5fa`, `--accent-secondary: #3b82f6` (Daylight: `#1d4ed8` / `#2563eb`, ink `#ffffff`)

---

## 3. Typography System

### 3.1 Font Families (100% Self-Hosted, `font-display: swap`)
- **UI Sans (`--font-stack`):** `"Inter"` (`400`, `600`, `700`, `800`) + system UI fallbacks.
- **Display Sans (`--font-display`):** `"Plus Jakarta Sans"` (`600`, `700`) for `--osd-movie-title`, `--osd-badge`, `--osd-sub`, `--osd-ep-code`, and hero titles.
- **Monospace (`--font-mono`):** Reserved strictly for diagnostics (`#player-stats`), Quick-Connect pairing codes, file sizes, and CLI/filesystem paths.

### 3.2 Responsive Type Scale

| Role | Token | Phone | Desktop | 10-Foot TV (`3m`) | Weight & Tracking |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Hero / View Title | `--fs-title` | `1.75rem` | `clamp(1.6rem, 2.4vw, 2.4rem)` (`1.8rem` base) | `clamp(2.75rem, 3.4vw, 4rem)` (`3.5rem` base) | `800`, `-0.03em`, `lh 1.15` |
| Section / Rail Title | `--fs-rail` | `1.15rem` | `1.15rem` | `1.9rem` | `700`, `-0.015em` |
| Card Title | `--fs-card` | `0.875rem` | `0.95rem` | `1.375rem` (`22px`) | `600`, `0em` |
| Card Subtitle | `--fs-card-sub` | `0.8rem` | `0.8rem` | `1.1875rem` (`19px`) | `600`, `0.02em` |
| Body Copy | `--fs-body` | `0.95rem` | `0.95rem` | `1.375rem` (`22px`) | `400`, `lh 1.5–1.6`, max `65ch–70ch` |
| Controls / Buttons | `--fs-control` | `0.85rem` | `0.85rem` | `1.25rem` (`20px`) | `600`–`700` |
| Metadata / Captions | `--fs-meta` | `0.8rem` | `0.8rem` | `1.1875rem` (`19px`) | `400`–`600`, `font-variant-numeric: tabular-nums` |

*TV Readability Floor:* No visible TV text falls below `19px` (`1.1875rem`). Desktop form controls use a `15px–16px` readable floor (`>= 16px` on mobile inputs to prevent browser auto-zoom).

---

## 4. 4px / 8px Spacing Grid, Radii & Z-Index Stack

### 4.1 Spacing Tokens (`4px` atomic increment, `8px` primary rhythm)

| Token | Value | Primary Use |
| :--- | :--- | :--- |
| `--space-1` | `4px` | Chip track internal padding, icon badge gaps, tight subtitle stacks |
| `--space-2` | `8px` | Minimum gap between adjacent touch targets, button icon+label spacing |
| `--space-3` | `12px` | Form control gaps, compact card internals, mobile grid gap |
| `--space-4` | `16px` | Card info padding (`14px 16px`), rail-head to cards gap |
| `--space-6` | `24px` | Desktop topbar horizontal gutter (`--safe-x`), modal padding, card grid gap |
| `--space-8` | `32px` | Hero padding, section bottom margins, OSD top/bottom safe padding |
| `--space-12` | `48px` | Minimum mobile touch-target height (`48px`), large section separators |
| `--space-14` | `56px` | TV D-pad control height (`56px`–`64px`) |

### 4.2 Breakpoints, Gutters & Containers
- **Container caps:** Library max width `--container-max: 1440px` (`none` on `[data-profile="tv"]`); `/admin` & `/user` settings column max width `--settings-max: 1080px`.
- **Profile Breakpoints:** Mobile phone (`<= 640px` / touch pointer), Desktop (`> 640px`), TV (`[data-profile="tv"]` detected by viewport + coarse/remote capabilities, `--safe-x: 5%` overscan padding).
- **Border Radii:** `6px` (`--radius-xs`) badges, `8px` (`--radius-sm`) inputs/buttons/dropdown rows, `12px` (`--radius-md`) cards/modals, `16px` (`--radius-lg`) hero showcase panels, `999px` (`--radius-pill`) navigation tracks, search bar, and OSD pills.
- **Z-Index Layers:** `--z-base: 1` (page), `--z-raised: 10` (focused cards, touch overlay), `--z-sticky: 100` (`#topbar`), `--z-dropdown: 160` (`#user-menu`, popovers), `--z-modal: 220` (`#theme-modal`, `#identify-modal`, `#auth-gate`), `--z-player: 9999` (`#player`), `--z-toast: 10000` (`#toast`).

---

## 5. Elevation & Shadows

| Token | Value | Use Case |
| :--- | :--- | :--- |
| `--shadow-sm` | `0 4px 12px rgba(0,0,0,0.28)` | Glider pills, compact popovers, secondary controls |
| `--shadow-md` | `0 12px 28px rgba(0,0,0,0.42)` | Hovered cards, OSD metadata pill |
| `--shadow-lg` | `0 20px 50px rgba(0,0,0,0.55)` | Dropdown menus, settings dialogs |
| `--shadow-overlay` | `0 24px 60px rgba(0,0,0,0.68)` | Hero container, Up-Next overlay, modals |
| `--shadow-accent` | `0 8px 22px var(--accent-glow)` | Primary CTA (`Hero Play`, `Save settings`, active chips) |
| `--shadow-focus` | `0 0 0 var(--focus-ring) var(--accent), 0 0 0 calc(var(--focus-ring) + 5px) var(--accent-glow)` | Unmistakable focus ring on keyboard & 3-metre TV D-pad |

---

## 6. Button Variants & Interaction States

Limit each primary region (Hero, Modal Footer, Form Bar) to **one Primary CTA**; keep supporting actions Secondary or Ghost.

| Variant | Surface / Border | Text Color | Radius | Use Case & Behavior |
| :--- | :--- | :--- | :--- | :--- |
| **Primary** | `--accent` fill, `2px` `--accent` border, `--shadow-accent` | `--accent-ink` | `10px` (CTA) / `999px` (pill) | `Play`, `Save settings`, `Sign in`. Hover: `-1px` Y or `brightness(1.08)` without resizing layout bounds. |
| **Secondary** | `--surface-highest` or translucent `--card-bg`, `1px` `--card-border` / `--border-strong` | `--text-primary` | `10px` / `999px` | `Episodes`, `Details`, `Trackers`, `Discard changes`, `Cancel`. |
| **Ghost** | `transparent` fill, `1px transparent` border | `--accent` or `--text-secondary` | `8px` | `See all`, `Back`, subtle table/list row actions. Hover reveals surface tint. |
| **Icon / Circular** | `--card-bg` (`rgba(23,28,32,0.85)` on OSD), `1px` `--card-border` | `--text-primary` | `50%` / `999px` | `Rescan`, `OSD Back`, `Mute`, `Settings`, `Fullscreen`. Must carry explicit `aria-label` + minimum `44px` (`48px` phone, `56px–64px` TV) hitbox. |
| **Pill / Segmented Chip** | Transparent over `--surface-low` track; active item sits above gliding `--accent` or `--surface-highest` pill | `--text-secondary` -> `--accent-ink` / `--text-primary` | `999px` | Top nav, Watch status chips, Seasons selector, Media Type toggle. |
| **Danger** | `--danger-surface` on hover, `1px` `--danger-border` | `--danger` | `8px`–`10px` | `Delete user`, `Sign out everywhere`, `Clear cache`, destructive confirmations. |

**Form Submit & Busy Rules:** Keep form submit buttons enabled until clicked so missing fields can display inline validation errors beside the control. Disable the triggering button *only while the async request is in flight*, showing a status phrase (`Saving…`, `Testing…`) without changing button dimensions.

---

## 7. Micro-Interaction Curves & Reduced Motion

1. **Context-Aware Curves (`static/tokens.css`):**
   - **Standard (`--ease-standard`: `cubic-bezier(0.2, 0, 0, 1)`):** Card hover lift (`transform` / `box-shadow`), button hover borders, menu row highlights (`140ms`–`200ms`).
   - **Emphasized / Spring-like (`--ease-emphasized`: `cubic-bezier(0.22, 1, 0.36, 1)`):** `.pill-glider` sliding indicator (`220ms`), modal/OSD entrances (`260ms`–`320ms`).
   - **Exit (`--ease-exit`: `cubic-bezier(0.4, 0, 1, 1)`):** Closures and dismissals run faster (`140ms`, `exit-faster-than-enter`) than openings (`220ms`–`300ms`).
2. **Performance & GPU-Only Rules:** Animate solely `transform` and `opacity` (plus `width`/`height` only on the single isolated `.pill-glider`). Never animate `top`, `left`, `margin`, or `padding` on scrolling cards or dense lists.
3. **Reduced Motion:** `@media (prefers-reduced-motion: reduce)` inside [static/tokens.css](file:///home/suraj/LiteJelly/static/tokens.css) collapses `--duration-*` tokens to `0.01ms` so pill glides, shimmers, and modal fades become instantaneous without disabling functionality.
