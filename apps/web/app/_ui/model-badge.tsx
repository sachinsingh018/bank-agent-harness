// A small text badge naming the model that produced a recommendation, taken from the recorded
// run data only. Displays the NVIDIA mark for Nemotron, the Anthropic mark for Claude, the
// Gemini mark for Gemini, and the DeepSeek mark for live demo runs alongside the text label,
// so colour and shape are never the only signal.

export interface BadgeFields {
  model_tag?: string | null;
  model_label?: string | null;
  reviewer_label?: string | null;
}

const NVIDIA_PATH =
  "M8.948 8.798v-1.43a6.7 6.7 0 0 1 .424-.018c3.922-.124 6.493 3.374 6.493 3.374s-2.774 3.851-5.75 3.851c-.398 0-.787-.062-1.158-.185v-4.346c1.528.185 1.837.857 2.747 2.385l2.04-1.714s-1.492-1.952-4-1.952a6.016 6.016 0 0 0-.796.035m0-4.735v2.138l.424-.027c5.45-.185 9.01 4.47 9.01 4.47s-4.08 4.964-8.33 4.964c-.37 0-.733-.035-1.095-.097v1.325c.3.035.61.062.91.062 3.957 0 6.82-2.023 9.593-4.408.459.371 2.34 1.263 2.73 1.652-2.633 2.208-8.772 3.984-12.253 3.984-.335 0-.653-.018-.971-.053v1.864H24V4.063zm0 10.326v1.131c-3.657-.654-4.673-4.46-4.673-4.46s1.758-1.944 4.673-2.262v1.237H8.94c-1.528-.186-2.73 1.245-2.73 1.245s.68 2.412 2.739 3.11M2.456 10.9s2.164-3.197 6.5-3.533V6.201C4.153 6.59 0 10.653 0 10.653s2.35 6.802 8.948 7.42v-1.237c-4.84-.6-6.492-5.936-6.492-5.936z";

const ANTHROPIC_PATH =
  "M17.3041 3.541h-3.6718l6.696 16.918H24Zm-10.6082 0L0 20.459h3.7442l1.3693-3.5527h7.0052l1.3693 3.5528h3.7442L10.5363 3.5409Zm-.3712 10.2232 2.2914-5.9456 2.2914 5.9456Z";

const DEEPSEEK_PATH =
  "M21.9 9.7c-.6-.3-1.4-.1-1.9.4-.6.6-1.2 1.1-1.9 1.3-.3-2.2-1.8-4.5-4.3-5.6-1.4-.6-2.9-.8-4.3-.6-.6-.8-1.6-1.4-2.7-1.5-.4 0-.7.3-.6.7.2.9.6 1.7 1.2 2.3-2.2 1-3.9 2.9-4.5 5.2-.6 2.3-.1 4.8 1.5 6.6 1.7 2 4.4 2.9 7.3 2.7 3.7-.2 6.8-2.3 8.1-5.4.9-.5 1.9-1.4 2.4-2.5.4-.9.4-1.8-.3-2.1-.4-.2-.8-.1-1.2.1.5-.8.8-1.8.4-2.4-.2-.3-.6-.6-1.2-.8zm-10.7 7.6c-1.8.2-3.4-.3-4.4-1.3-.9-.9-1.2-2.2-.9-3.5.4-1.8 2.1-3.3 4.3-3.6 2.4-.3 4.5.9 5.2 2.8.5 1.3.2 2.8-.7 3.9-.9 1-2.1 1.6-3.5 1.7zm-.9-5.2a1.1 1.1 0 1 0 0 2.2 1.1 1.1 0 0 0 0-2.2z";

const GEMINI_PATH =
  "M12 2C12 7.52285 7.52285 12 2 12C7.52285 12 12 16.4772 12 22C12 16.4772 16.4772 12 22 12C16.4772 12 12 7.52285 12 2Z";

export function modelVendor(
  tag: string | null | undefined,
): "nvidia" | "anthropic" | "deepseek" | "gemini" | "other" {
  const norm = (tag ?? "").toLowerCase();
  if (norm.includes("nemotron") || norm.includes("nvidia")) return "nvidia";
  if (norm.includes("claude") || norm.includes("anthropic")) return "anthropic";
  if (norm.includes("deepseek")) return "deepseek";
  if (norm.includes("gemini")) return "gemini";
  return "other";
}

export function ModelMark({
  tag,
  size = 14,
}: {
  tag: string | null | undefined;
  size?: number;
}) {
  const vendor = modelVendor(tag);
  return (
    <svg
      className={`model-mark model-mark-${vendor}`}
      viewBox="0 0 24 24"
      width={size}
      height={size}
      aria-hidden="true"
    >
      {vendor === "nvidia" ? (
        <path d={NVIDIA_PATH} fill="currentColor" />
      ) : vendor === "anthropic" ? (
        <path d={ANTHROPIC_PATH} fill="currentColor" />
      ) : vendor === "deepseek" ? (
        <path d={DEEPSEEK_PATH} fill="currentColor" />
      ) : vendor === "gemini" ? (
        <path d={GEMINI_PATH} fill="currentColor" />
      ) : (
        <rect
          x="4"
          y="4"
          width="16"
          height="16"
          rx="2"
          fill="none"
          stroke="currentColor"
          strokeWidth="2.2"
        />
      )}
    </svg>
  );
}

/** Returns null when the run has no recorded model label. */
export function ModelBadge({ fields }: { fields: BadgeFields | null | undefined }) {
  const label = fields?.model_label;
  if (!fields || !label) return null;
  const tag = fields.model_tag ?? null;
  return (
    <span className={`model-badge model-${tag ?? "unknown"}`} data-model-tag={tag ?? "unknown"}>
      <ModelMark tag={tag} size={14} />
      <span>Model: {label}</span>
      {fields.reviewer_label && <span>Checker: {fields.reviewer_label}</span>}
    </span>
  );
}
