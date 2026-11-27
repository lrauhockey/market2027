# Design System: Tracking Dashboard (Dark Mode)

## 1. Core Principles
- **Agent Instruction:** This document is the strict source of truth for all UI component generation, CSS variables, and inline styling. Do not deviate from these design tokens.
- **Purpose:** A data-dense dashboard for tracking analytics. The UI must prioritize legibility and data hierarchy over decoration.
- **Dark-Theme Foundations:** We use dark gray (`#121212`) rather than pure black to reduce eye strain and allow for surface elevation.

## 2. Typography
- **Primary Font:** Inter, Roboto, or system-ui.
- **Monospace Font:** JetBrains Mono or Fira Code (Must be used for all tabular data, financial tickers, yields, and health metrics to ensure numerical alignment).
- **Font Weights:**
  - `400` (Regular): Standard body text.
  - `500` (Medium): Column headers, secondary labels.
  - `600` (Semi-bold): Primary data points, active states.

## 3. Surface & Elevation Architecture
To separate overlapping elements (like dropdowns or floating action panels), we use variations in surface lightness rather than borders or shadows.

*   `--surface-base`: `#121212` (The main app background)
*   `--surface-elevated-1`: `#1E1E1E` (Default card backgrounds, widget containers)
*   `--surface-elevated-2`: `#272727` (Hover states, interactive list items)
*   `--surface-overlay`: `#323232` (Modals, popovers, dropdown menus)
*   `--border-subtle`: `#2A2A2A` (Used sparingly to divide sections when elevation isn't enough)

## 4. Typography Tokens (Foregrounds)
Text opacity is reduced to maintain comfortable contrast ratios on dark backgrounds.

*   `--text-primary`: `#FFFFFF` at 87% opacity (High emphasis: primary numbers, active tab titles)
*   `--text-secondary`: `#FFFFFF` at 60% opacity (Medium emphasis: table headers, timestamps, descriptive text)
*   `--text-muted`: `#FFFFFF` at 38% opacity (Low emphasis: disabled states, placeholder text)

## 5. Semantic Hot Spot Colors
These colors are specifically desaturated for dark mode to prevent visual vibration while remaining distinct for quick scanning.

*   **Positive / Success** (Green)
    *   *Usage:* Positive yield, completed daily workout routines, system online.
    *   `--color-success-base`: `#4ADE80` (Emerald - Use for text/icons)
    *   `--color-success-bg`: `rgba(74, 222, 128, 0.15)` (Use for highlighting rows or badge backgrounds)

*   **Negative / Danger** (Red)
    *   *Usage:* Market drawdowns, missed health targets, active stop-loss triggers.
    *   `--color-danger-base`: `#F87171` (Rose - Use for text/icons)
    *   `--color-danger-bg`: `rgba(248, 113, 113, 0.15)` (Use for highlighting rows or badge backgrounds)

*   **Warning / Alert** (Amber)
    *   *Usage:* Approaching capacity, expiring tokens, moderate risk indicators.
    *   `--color-warning-base`: `#FBBF24` (Amber - Use for text/icons)
    *   `--color-warning-bg`: `rgba(251, 191, 36, 0.15)`

*   **Info / Neutral** (Blue)
    *   *Usage:* Informational tags, primary interactive buttons, links.
    *   `--color-info-base`: `#60A5FA` (Blue - Use for text/icons)
    *   `--color-info-bg`: `rgba(96, 165, 250, 0.15)`

## 6. Component Guidelines
- **Cards:** Use `--surface-elevated-1` with no border and a subtle `4px` border-radius.
- **Data Tables:**
  - Headers should use `--text-secondary` with `500` weight.
  - Data cells containing metrics must use the Monospace font.
  - Use `--surface-elevated-2` for row hover states.
- **Badges/Pills:** When showing a status (e.g., "Active" or "Overdue"), use the corresponding semantic `--color-*-bg` for the pill background and `--color-*-base` for the pill text.