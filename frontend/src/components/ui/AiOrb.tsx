import { ThinkingOrb } from "thinking-orbs";
import type { ComponentProps } from "react";

type AiOrbProps = ComponentProps<typeof ThinkingOrb>;

/**
 * Loading indicator for AI/LLM work (chat replies, suggestions, generation,
 * translation). Use it instead of a generic spinner wherever the wait is a
 * model call; keep Loader2 for plain network or file I/O.
 *
 * Theme follows the `dark`/`light` class ThemeProvider sets on <html>.
 * Sizes are presets of the library: 20 inline, 64 avatar.
 */
export function AiOrb({ size = 20, ...rest }: AiOrbProps) {
  return <ThinkingOrb size={size} {...rest} />;
}
