/** One hand-drawn icon set, 24px grid, 1.6px stroke, currentColor.
 *
 * No icon dependency: the product's material is paper, stamps and shelves,
 * so the set stays plain line work. Every glyph is `aria-hidden` — the text
 * next to it always carries the meaning. */

export type IconName =
  | "mark"
  | "image"
  | "pdf"
  | "document"
  | "text"
  | "other"
  | "upload"
  | "eye"
  | "download"
  | "pencil"
  | "trash"
  | "chevron"
  | "refresh"
  | "alert"
  | "x";

const GLYPHS: Record<IconName, React.JSX.Element> = {
  mark: (
    <>
      <path d="M7 3h7l4 4v14H7z" />
      <path d="M14 3v4h4" />
    </>
  ),
  image: (
    <>
      <rect x="3.5" y="4.5" width="17" height="15" rx="1" />
      <circle cx="9" cy="10" r="1.4" />
      <path d="m4.5 17 4.5-4.5 3 3 3-3 4.5 4.5" />
    </>
  ),
  pdf: (
    <>
      <path d="M6.5 3h7l4 4v14h-11z" />
      <path d="M13.5 3v4h4" />
      <path d="M10 11h4v6l-2-1.5L10 17z" />
    </>
  ),
  document: (
    <>
      <path d="M6.5 3h7l4 4v14h-11z" />
      <path d="M13.5 3v4h4" />
      <path d="M9 12h6M9 15h6M9 18h3" />
    </>
  ),
  text: (
    <>
      <path d="M4 7h16M4 12h16M4 17h10" />
    </>
  ),
  other: (
    <>
      <path d="M12 3.2 20 7.8v8.4L12 20.8 4 16.2V7.8z" />
      <path d="m4 7.8 8 4.5 8-4.5" />
      <path d="M12 12.3v8.5" />
    </>
  ),
  upload: (
    <>
      <path d="M12 16V4" />
      <path d="m7.5 8.5 4.5-4.5 4.5 4.5" />
      <path d="M4 15v4h16v-4" />
    </>
  ),
  eye: (
    <>
      <path d="M2.5 12S6 6.5 12 6.5 21.5 12 21.5 12 18 17.5 12 17.5 2.5 12 2.5 12Z" />
      <circle cx="12" cy="12" r="2.6" />
    </>
  ),
  download: (
    <>
      <path d="M12 4v12" />
      <path d="m7.5 11.5 4.5 4.5 4.5-4.5" />
      <path d="M4 20h16" />
    </>
  ),
  pencil: (
    <>
      <path d="M4 20h4L19 9l-4-4L4 16z" />
      <path d="m13.5 6.5 4 4" />
    </>
  ),
  trash: (
    <>
      <path d="M4 7h16" />
      <path d="M9 7V4h6v3" />
      <path d="M6.5 7 7.5 20h9l1-13" />
      <path d="M10 11v5.5M14 11v5.5" />
    </>
  ),
  chevron: <path d="m9 6 6 6-6 6" />,
  refresh: (
    <>
      <path d="M20 12a8 8 0 1 1-2.34-5.66" />
      <path d="M20 4v5h-5" />
    </>
  ),
  alert: (
    <>
      <path d="M12 3.5 2.5 20h19z" />
      <path d="M12 9.5v4.5" />
      <circle cx="12" cy="17" r="0.6" fill="currentColor" stroke="none" />
    </>
  ),
  x: <path d="m6 6 12 12M18 6 6 18" />,
};

export function Icon({
  name,
  size = 20,
  className,
}: {
  name: IconName;
  size?: number;
  className?: string;
}): React.JSX.Element {
  return (
    <svg
      viewBox="0 0 24 24"
      width={size}
      height={size}
      fill="none"
      stroke="currentColor"
      strokeWidth={1.6}
      strokeLinecap="round"
      strokeLinejoin="round"
      className={className}
      aria-hidden="true"
      focusable="false"
    >
      {GLYPHS[name]}
    </svg>
  );
}
