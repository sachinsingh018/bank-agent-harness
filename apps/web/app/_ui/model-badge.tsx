// A small text badge naming the model that produced a recommendation, taken from the recorded
// run data only. The mark is an abstract monogram, not a logo, and the text label is always
// shown, so colour is never the only signal. Missing fields hide the badge.

export interface BadgeFields {
  model_tag?: string | null;
  model_label?: string | null;
  reviewer_label?: string | null;
}

function Mark({ tag }: { tag: string | null | undefined }) {
  // Abstract shapes: a diamond for nemotron, a ring with a dot for claude, a square otherwise.
  return (
    <svg className="model-mark" viewBox="0 0 12 12" width="12" height="12" aria-hidden="true">
      {tag === "nemotron" ? (
        <path d="M6 1 11 6 6 11 1 6Z" fill="currentColor" />
      ) : tag === "claude" ? (
        <>
          <circle cx="6" cy="6" r="4.5" fill="none" stroke="currentColor" strokeWidth="1.5" />
          <circle cx="6" cy="6" r="1.5" fill="currentColor" />
        </>
      ) : (
        <rect x="2" y="2" width="8" height="8" fill="none" stroke="currentColor" strokeWidth="1.5" />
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
      <Mark tag={tag} />
      <span>Model: {label}</span>
      {fields.reviewer_label && <span>Checker: {fields.reviewer_label}</span>}
    </span>
  );
}
